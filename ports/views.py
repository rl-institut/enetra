import inspect
import logging
import traceback
from collections.abc import Iterable
from dataclasses import asdict
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from datetime import datetime
from datetime import timedelta
from itertools import chain
from typing import ClassVar
from uuid import UUID
from uuid import uuid4

import numpy as np
from asgiref.sync import sync_to_async
from django.apps.registry import apps
from django.conf import settings
from django.contrib.auth.decorators import login_required
from django.contrib.auth.models import Group
from django.contrib.auth.models import User
from django.core import signing
from django.core.exceptions import FieldDoesNotExist
from django.db.models import BooleanField
from django.db.models import ForeignObjectRel
from django.db.models import Model as DjangoModel
from django.db.models import ObjectDoesNotExist
from django.db.models import Prefetch
from django.db.models import Value
from django.db.transaction import atomic
from django.forms import model_to_dict
from django.http import Http404
from django.http import HttpRequest
from django.http import HttpResponseBadRequest
from django.http import HttpResponseForbidden
from django.http import JsonResponse
from django.http import StreamingHttpResponse
from django.http.response import HttpResponse
from django.shortcuts import aget_object_or_404  # noqa
from django.shortcuts import get_object_or_404  # noqa
from django.shortcuts import redirect  # noqa
from django.shortcuts import render  # noqa
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.formats import number_format
from django.utils.http import urlsplit
from django.views.decorators.http import require_http_methods
from django.views.generic import View
from guardian.shortcuts import assign_perm
from guardian.shortcuts import get_objects_for_user
from guardian.utils import clean_orphan_obj_perms

from core.models import Invite
from core.views import ensure_project_rights
from ports.models import update_scenario_post_save
from ports.results import GridTypeSummary
from ports.results import ScenarioSummary
from ports.results import SingleGridSummary
from ports.results import area_generation
from ports.results import areas_feature_collection
from ports.results import grid_summary
from ports.results import merge_grid_summaries_and_add_percent
from ports.results import scenario_summary
from ports.util import get_items_to_be_deleted

from . import models  # needed to get all component classes
from . import tasks
from .authorization import has_area_authorization_from_uuids
from .authorization import has_authorization
from .constants import SET_FIELD_PREFIX
from .constants import USE_TEMPLATE
from .create_placeholder_scenario import create_scenario as create_placeholder_scenario
from .forms import AreaItemFormFactory
from .forms import ChangeProjectForm
from .forms import ChangeScenarioForm
from .forms import ChangeTimeseriesForm
from .forms import CreateProjectForm
from .forms import CreateScenarioForm
from .forms import EnergyCostForm
from .forms import ScenarioItemFormFactory
from .forms import TemplateFormFactory
from .forms import TimeseriesUploadForm
from .models import Area
from .models import ChangedItem
from .models import DeletedItem
from .models import ElectricComponent
from .models import ElectricComponentTemplate
from .models import EnergyCost
from .models import Grid
from .models import ItemTemplate
from .models import Load
from .models import Project
from .models import Scenario
from .models import ScenarioItem
from .models import Storage
from .models import StorageTemplate
from .models import Timeseries
from .util import duplicate_project
from .util import duplicate_scenario
from .util import duplicate_scenario_with_permissions
from .util import get_template_model
from .util import get_template_scenarios
from .util import get_timeseries_for_user

logger = logging.getLogger(__name__)


def merge_instances_data(instances) -> dict:
    """Cast instances to dict and only keep key/value pairs for keys which share a single value

    Foreign keys are cast to internal_ids.
    Only works on instances of the same Modeltype.
    If instance do not hold the cached objects with internal_ids, all instances are refetched in a single query

    If Grid should ever be cast to dict, make sure to prefetch the related objects if they are not cached
    """
    exclude = {"manager", "updated_user"}
    # internal_id is on the ForeignKey objects. If the instance does not hold this data yet,
    # iterating over all instances fetches them n times

    Model: DjangoModel = instances[0]._meta.model
    related_fields = [
        field
        for field in Model._meta.concrete_fields
        if field.is_relation and field.name not in exclude
    ]
    refetch = False
    for instance in instances:
        assert instance._meta.model == Model
        for field in related_fields:
            if field.name not in instance._state.fields_cache and getattr(instance, field.attname):
                refetch = True
    if refetch:
        instances_w_all_selected = Model.objects.filter(
            id__in=[x.id for x in instances]
        ).select_related(*[f.name for f in related_fields])

    else:
        instances_w_all_selected = instances

    instances_w_all_selected = list(instances_w_all_selected)
    merged_data = model_to_dict_w_internal_id(instances_w_all_selected[0], exclude=exclude)
    for x in instances_w_all_selected[1:]:
        data = model_to_dict_w_internal_id(x, exclude=exclude)
        for key, value in data.items():
            if merged_data.get(key) != value and key in merged_data:
                del merged_data[key]
    return merged_data


def generate_template_data(template_internal_id, Model, user, Form):
    template_data = {}
    template_model = get_template_model(Model)
    if template := template_model.objects.filter(
        manager=user, internal_id=template_internal_id
    ).first():
        for field in Form.base_fields:
            if field in (
                "manager",
                "updated_user",
                "internal_id",
                "id",
                "created_at",
                "updated_at",
            ):
                continue
            template_value = vars(template).get(field)
            if template_value is not None:
                template_data[field] = template_value
    return template_data


def debug_switch_user(request, username: str):
    from django.contrib.auth import login
    from django.contrib.auth import logout

    if username == "SUPERUSER":
        user = User.objects.filter(is_superuser=True).first()
    else:
        user = User.objects.filter(username=username).first()
    if user:
        logout(request)
    login(request, user, backend="django.contrib.auth.backends.ModelBackend")
    return render(request, "ports/partials/user_debug_buttons.html", {})


def patch_area(request, scenario_internal_id: UUID):
    internal_id = request.POST.get("internal_id")
    area = Area.objects.get(scenario__internal_id=scenario_internal_id, internal_id=internal_id)
    form = AreaItemFormFactory()(instance=area, data=request.POST)
    try:
        if form.is_valid():
            form.save()
            return HttpResponse(b"success")
    except ValueError:
        pass
    return HttpResponse(b"failed")


def get_scenario_updates(scenario, user, last_update, last_change):
    created_items = []
    changed_items = []
    deleted_items = []
    related_areas = set()
    port_models = apps.get_app_config("ports").get_models()
    for Model in port_models:
        base_filter = {}
        if Model in [Scenario, ChangedItem]:
            continue
        if not issubclass(Model, ScenarioItem):
            continue
        if Model in [DeletedItem]:
            filter = {
                "created_at__gt": last_update,
                "created_at__lte": last_change,
            }
            items = list(DeletedItem.objects.filter(scenario=scenario).filter(**filter))
            for i in items:
                Model = i.content_type.model_class()
                data = model_to_dict(i)
                del data["content_type"]
                cleaned_data = {}
                for key, value in data.items():
                    cleaned_data[Model._meta.get_field(key).attname] = value
                model_item = Model(**cleaned_data)
                deleted_items.append(model_item)
            continue
        if Model == Timeseries:
            # Updates for Timeseries are only sent for the manager
            # Otherwise new Timeseries would appear for other user
            base_filter = {"manager": user}

        # created items
        filter = {"created_at__gt": last_update, "created_at__lte": last_change}
        filter |= base_filter
        base_qs = Model.objects.filter(scenario=scenario)
        model_has_area = hasattr(Model, "area")
        if model_has_area:
            base_qs = base_qs.prefetch_related("area")
        new_created_items = list(base_qs.filter(**filter))
        created_items.extend(new_created_items)

        # changed items
        filter = {
            "created_at__lte": last_update,
            "updated_at__gt": last_update,
            "updated_at__lte": last_change,
        }
        filter |= base_filter

        new_changed_items = list(base_qs.filter(**filter))
        changed_items.extend(new_changed_items)
        if model_has_area:
            for item in new_changed_items + new_created_items:
                related_areas.add(item.area)

    # add areas which are not part of the update list
    updated_set = {i.internal_id for i in created_items + changed_items}
    for related_area in related_areas:
        if related_area.internal_id not in updated_set:
            changed_items.append(related_area)

    return created_items, changed_items, deleted_items


def changes_count(request, scenario_internal_id: UUID):
    """Get the count of changes as partial update

    Piggybacks the request to update the page with new content (from other users)
    """
    scenario: Scenario = get_object_or_404(Scenario, internal_id=scenario_internal_id)
    if not has_authorization(scenario.project, request.user, "details"):
        return HttpResponseForbidden("No access")
    context = {}
    last_update = request.GET.get("updated_at")
    last_change = scenario.items_updated_at
    context["updated_at"] = last_change
    context["changed"] = False
    if last_update:
        last_update = datetime.fromisoformat(last_update)
        if scenario.items_updated_at > last_update:
            context["changed"] = True
            created_items, changed_items, deleted_items = get_scenario_updates(
                scenario, request.user, last_update, last_change
            )

            base_qs = Area.objects.filter(scenario=scenario)
            allowed_details_ids = set(
                get_objects_for_user(request.user, "details", base_qs).values_list("id", flat=True)
            )
            managed_area_ids = set(
                base_qs.filter(manager=request.user).values_list("id", flat=True)
            )
            allowed_details_ids_union = allowed_details_ids.union(managed_area_ids)
            for items in [created_items, changed_items]:
                for item in items:
                    if isinstance(item, Area):
                        area_id = item.id
                    else:
                        try:
                            area_id = item.area_id
                        except AttributeError:
                            # instances without area are not authorized as
                            # secure default
                            continue
                    if area_id in allowed_details_ids_union:
                        item.has_authorization = True

            # fetch areas again with added related_sets. this might be not performant for large queries
            # but since changes are emitted regularly, the count is expected to be small
            area_ids = []
            for item in changed_items + created_items:
                if isinstance(item, Area):
                    area_ids.append(item.id)
            areas_w_prefetch = {
                x.id: x for x in prefetch_all_related(Area.objects.filter(id__in=area_ids))
            }

            AreaForm = AreaItemFormFactory()
            # use a area instance with all the related objects already fetched for the geom form
            # which displays components
            for item in changed_items + created_items:
                if isinstance(item, Area):
                    area = areas_w_prefetch[item.id]
                    # pass authorization to the geom form
                    area.has_authorization = item.has_authorization
                    item.geom_form = AreaForm(instance=area)

            context["created_items"] = created_items
            context["changed_items"] = changed_items
            context["deleted_items"] = deleted_items

            # add callback so created_items from user are clicked
            for item in created_items:
                if item.updated_user == request.user:
                    item.callback = "this.click();"

    # Reuse the calculated changes
    count = request.GET.get("all_changes_count", None)
    if not count or context["changed"]:
        count = 0
        port_models = apps.get_app_config("ports").get_models()
        # Create a mapping for all scenario items
        for Model in port_models:
            if issubclass(Model, ScenarioItem):
                count += Model.objects.filter(scenario=scenario).count()

    context["all_changes_count"] = count
    context["scenario"] = scenario
    response = render(request, "ports/partials/changes_count.html", context)
    if context["changed"]:
        response["HX-Trigger"] = "map-redraw"
    return response


def geometries(request, scenario_internal_id: UUID):
    scenario: Scenario = get_object_or_404(Scenario, internal_id=scenario_internal_id)
    if not has_authorization(scenario.project, request.user, "details"):
        return HttpResponseForbidden("No access")
    context = {}
    base_query = Area.objects.filter(scenario=scenario)
    base_query = prefetch_all_related(base_query)
    all_areas = list(base_query)

    base_qs = Area.objects.filter(scenario=scenario)
    allowed_details_ids = set(
        get_objects_for_user(request.user, "details", base_qs).values_list("id", flat=True)
    )
    managed_area_ids = set(base_qs.filter(manager=request.user).values_list("id", flat=True))
    allowed_details_ids_union = allowed_details_ids.union(managed_area_ids)

    area_forms = []
    AreaForm = AreaItemFormFactory()
    for a in all_areas:
        form = AreaForm(instance=a)
        if a.id in allowed_details_ids_union:
            a.has_authorization = True
        area_forms.append(form)

    context["area_forms"] = area_forms
    context["scenario"] = scenario
    response = render(request, "ports/partials/geometries.html", context)
    return response


def changes(request, scenario_internal_id: UUID):
    """View for changelog

    Different filter options are supported for timespans and user
    """
    scenario: Scenario = get_object_or_404(Scenario, internal_id=scenario_internal_id)
    if not has_authorization(scenario.project, request.user, "details"):
        return HttpResponseForbidden("No access")
    days = int(request.GET.get("days", "90"))
    otherchanges = request.GET.get("otherchanges", "false").lower() == "true"
    query_time = timezone.now().astimezone() - timedelta(days=days)

    filter = {"scenario": scenario, "created_at__gte": query_time}
    changed_items_query = ChangedItem.objects.filter(**filter)
    user_filter = filter | {"updated_user": request.user}
    other_exclude = {"updated_user": request.user}
    user_changes_count = changed_items_query.filter(manager=request.user).count()
    other_changes_count = changed_items_query.exclude(manager=request.user).count()

    user_changes_count = 0
    other_changes_count = 0
    port_models = apps.get_app_config("ports").get_models()
    # Create a mapping for all scenario items
    for Model in port_models:
        # only count scenario items
        if issubclass(Model, ScenarioItem):
            other_changes_count += Model.objects.filter(**filter).exclude(**other_exclude).count()
            user_changes_count += Model.objects.filter(**user_filter).count()

    exclude = {}
    if otherchanges:
        exclude = other_exclude
        filter = filter
    else:
        filter = user_filter
        exclude = {}

    original_items_dict = dict()
    port_models = apps.get_app_config("ports").get_models()
    # Create a mapping for all scenario items
    for Model in port_models:
        if Model in [DeletedItem, ChangedItem, Scenario]:
            continue
        if not issubclass(Model, ScenarioItem):
            continue
        original_items = Model.objects.filter(scenario=scenario)
        original_items_dict[Model] = {x.internal_id: x for x in original_items}

    item_original_item = []
    # NOTE: get_models is an iterator and has to be reset
    port_models = apps.get_app_config("ports").get_models()
    for Model in port_models:
        if Model == Scenario:
            continue
        if not issubclass(Model, ScenarioItem):
            continue
        if Model == DeletedItem:
            for item in Model.objects.filter(**filter).exclude(**exclude):
                item_original_item.append(
                    {
                        "status": "deleted",
                        "time": item.created_at,
                        "item": item,
                        "original_item": None,
                    }
                )
        elif Model == ChangedItem:
            for item in Model.objects.filter(**filter).exclude(**exclude):
                # Original item might have been deleted
                item_original_item.append(
                    {
                        "status": "changed",
                        "time": item.created_at,
                        "item": item,
                        "original_item": original_items_dict[item.content_type.model_class()].get(
                            item.internal_id
                        ),
                    }
                )
        else:
            for item in Model.objects.filter(**filter).exclude(**exclude):
                item_original_item.append(
                    {
                        "status": "created",
                        "time": item.created_at,
                        "item": item,
                        "original_item": item,
                    }
                )
    item_original_item = sorted(item_original_item, key=lambda x: x["time"], reverse=True)

    context = {}
    context["item_original_items"] = item_original_item
    context["scenario"] = scenario
    context["all_changes_count"] = len(item_original_item)
    context["user_changes_count"] = user_changes_count
    context["other_changes_count"] = other_changes_count

    return render(request, "ports/partials/detail_sidebar/detail_sidebar_changes.html", context)


def prefetch_all_related(qs):
    """Add all related component sets (electric components and storage) to the query,
    joining the related objects shown in the map popup (e.g. the solar profile)"""
    model = qs.model
    prefetches = [
        # prefetch gets the components like solar, generator etc.
        # the queryset also selects related values, like solar_set__profile
        # without it area.solar_set.first().profile.name would generate an extra query
        # on each solar instance lookup
        Prefetch(
            field.get_accessor_name(),
            queryset=field.related_model.objects.select_related(
                *field.related_model.popup_select_related()
            ),
        )
        for field in model._meta.get_fields()
        if isinstance(field, ForeignObjectRel)
        and field.auto_created
        and not field.hidden
        and issubclass(field.related_model, ElectricComponent | Storage)
    ]
    return qs.prefetch_related(*prefetches)


def get_home_context(user: User, scenario: Scenario):
    data = {}
    scenario = scenario or Scenario.objects.select_related("project").last()
    data["scenario"] = scenario
    data["project"] = scenario.project
    data["create_scenario_form"] = CreateScenarioForm(base_scenario=scenario)
    data["scenarios"] = Scenario.objects.filter(project=scenario.project).exclude(
        project__isnull=True
    )
    data["Area"] = Area

    base_qs = Area.objects.filter(scenario=scenario)
    allowed_details_ids = set(
        get_objects_for_user(user, "details", base_qs).values_list("id", flat=True)
    )

    managed_area_ids = set(base_qs.filter(manager=user).values_list("id", flat=True))
    allowed_details_ids_union = allowed_details_ids.union(managed_area_ids)

    electric_components = dict()

    grids = (
        Grid.objects.filter(scenario=scenario)
        .prefetch_related("areas")
        .select_related("connected_to", "load")
    )
    data["grids"] = grids

    for m in apps.get_models():
        if issubclass(m, ElectricComponent):
            # create queries for all electriccomponenent models like
            # key is model_name + "s" ,e.g. solars, heatings, generators
            key = f"{m._meta.model_name}s"
            items = list(m.objects.filter(scenario=scenario))
            for item in items:
                if item.area_id in allowed_details_ids_union:
                    item.has_authorization = True
            data[key] = items
            electric_components[key] = items

    # put the queries in a dict to, so we can directly iterate over them
    data["electric_components"] = electric_components

    # important:  prefetch all related models to avoid n+1 queries
    # all_areas = list(prefetch_all_related(base_qs))
    # areas dont need prefetching anymore since only geometries need the components
    areas = list(base_qs)

    for area in areas:
        if area.id in allowed_details_ids_union:
            area.has_authorization = True

    data["areas"] = areas

    # Get all template Classes automatically. They are subclasses from ItemTemplate but not from ScenarioItem
    # Also Skip abstract classes
    template_models = [
        cls
        for _, cls in inspect.getmembers(models, inspect.isclass)
        if issubclass(cls, ItemTemplate)
        and not issubclass(cls, ScenarioItem)
        and not cls._meta.abstract
    ]
    data["template_models"] = template_models
    data["item_templates"] = get_user_templates(user)

    data["profile_timeseries"] = get_timeseries_for_user(user, scenario)
    data["profile_upload_form"] = TimeseriesUploadForm()

    energy_cost, _ = EnergyCost.get_or_create_for_scenario(scenario)
    data["energy_cost_form"] = EnergyCostForm(instance=energy_cost)

    return data


def gen_message(msg: str | None = None, event: str | None = None) -> str:
    lines = []
    if event:
        lines.append(f"event: {event}")
    if msg:
        for line in msg.splitlines():
            lines.append(f"data: {line}")

    return "\n".join(lines) + "\n\n"


async def scenario_updates(request, scenario_internal_id: UUID):
    """Async loop which checks for updates

    When finding changes the client is notified via a custom event.
    Use redis since its considerably lower in load in comparison to database polling
    """
    if not settings.REDIS_AVAILABLE:
        return HttpResponse("Live updates unavailable: Redis is not reachable.", status=503)

    import redis.asyncio as redis

    scenario: Scenario = await aget_object_or_404(
        Scenario.objects.select_related("project"), internal_id=scenario_internal_id
    )
    # cast to async so event loop is not blocked. standard sync orm calls are not allowed inside async
    if not await sync_to_async(has_authorization)(scenario.project, request.user, "details"):
        return HttpResponseForbidden("No access")

    async def event_stream():
        async with redis.from_url(settings.REDIS_URL) as r, r.pubsub() as pubsub:
            await pubsub.subscribe(f"scenario:{scenario.id}")
            while True:
                # force message every N seconds
                message = await pubsub.get_message(timeout=15)
                if message is None:
                    # message so the client does not close the connection
                    msg = gen_message(event="keep_alive", msg="")
                elif message["type"] == "message":
                    msg = gen_message(event="scenario_changed", msg="changed")
                else:
                    continue
                yield msg

    response = StreamingHttpResponse(event_stream(), status=200, content_type="text/event-stream")
    # set explicitly that no compression (gzipmiddleware) takes place.
    # gzip gathers the streaming response into chunks to be large enough for efficient compression. we dont want that but the stream to be flushed on each yield
    response["Content-Encoding"] = "Identity"
    # stop nginx from buffering
    response["X-Accel-Buffering"] = "no"
    response["Cache-Control"] = "no-cache"

    return response


def home(request):
    """Handle tool requests without scenario id
    Only meant for development
    TODO: Remove for prod
    """
    if settings.DEBUG and (request.GET.get("new") or Scenario.objects.count() == 0):
        # NOTE: during development call /?new=true
        # to create a new placeholder scenario
        s = create_placeholder_scenario()
        s.name = request.GET.get("new", "NewScenario")
        s.save(update_fields=["name"])
        return redirect(
            reverse(
                "ports:enetra_tool",
                kwargs={"scenario_internal_id": s.internal_id},
            )
        )
    if request.GET.get("internal_id"):
        s_internal_id = request.GET.get("internal_id")
    else:
        if settings.DEBUG:
            # fallback for development
            s_internal_id = Scenario.objects.order_by("created_at").last().internal_id
        else:
            # no scenario id --> back to base view (redirect of core:login)
            return redirect(reverse("core:login"))
    return redirect(
        reverse(
            "ports:enetra_tool",
            kwargs={"scenario_internal_id": s_internal_id},
        )
    )


def group_errors(errors, scenario):
    """Transform errors into groups to be rendered.

    Each group has an error title
    Each item gets a label
    Each item gets a action which happens on click. In most cases it selects the item via js.
    Some items are not listed and fetched via htmx instead and inserted into a modal or the sidebar.

    """
    ErrorType = tasks.ModelErrorType
    groups: dict[tuple, dict] = {}

    def add(key: tuple, title: str, instance: ScenarioItem, label: str) -> None:
        group = groups.setdefault(key, {"title": title, "entries": {}})
        url = reverse(
            "ports:details",
            kwargs={"scenario_internal_id": scenario.internal_id, "model": instance.model_name()},
        )
        group["entries"].setdefault(
            instance.internal_id,
            (
                (instance.created_at, instance.pk),
                {
                    "label": label,
                    "internal_id": instance.internal_id,
                    # fallback when no list item listens to select-instance-<internal_id>
                    "url": f"{url}?internal_id={instance.internal_id}",
                    # grids are edited in a modal, everything else in the detail sidebar
                    "target": "#modal-container"
                    if isinstance(instance, Grid)
                    else "#detailSidebar",
                },
            ),
        )

    for e in errors:
        item = e.item
        # bus related types exist per carrier, so the type label is the group title
        if e.type.name.startswith("MISSING_BUS_"):
            # list the area, the component only lacks the area's grid connection
            add((e.type,), e.type.label, item.area, item.area.name)
        elif e.type.name.startswith("MULTIPLE_BUSSES_"):
            grid_names = ", ".join(grid.name for grid in e.details["grids"])
            add((e.type,), e.type.label, item, f"{item.name} ({grid_names})")
        elif e.type in (
            ErrorType.INVALID_CONNECTION_CARRIER,
            ErrorType.INVALID_CONNECTION_SCENARIO,
        ):
            add((e.type,), e.type.label, item, f"{item.name} → {item.connected_to.name}")
        elif e.type == ErrorType.MISSING_VALUE:
            field_names = ", ".join(
                str(item._meta.get_field(name).verbose_name) for name in e.details["fields"]
            )
            add(
                (e.type, item.model_name()),
                f"{item._meta.verbose_name_plural}: {e.type.label}",
                item,
                f"{item.name} ({field_names})",
            )
        else:
            add(
                (e.type, item.model_name()),
                f"{item._meta.verbose_name_plural}: {e.type.label}",
                item,
                item.name,
            )
    return groups


@login_required()
def calculate_scenario(request, scenario_internal_id: UUID):
    scenario = get_object_or_404(Scenario, internal_id=scenario_internal_id)
    # TODO: darf jeder nutzer die simulation starten?
    if not has_authorization(scenario.project, request.user, "details"):
        return HttpResponseForbidden("Sie haben keine erlaubnis für dieses Projekt")
    template_name = "ports/partials/scenario_calculation_modal.html"

    context = dict(id=f"{scenario.internal_id}-calculation-modal", scenario=scenario)
    # User wants to simulate, only update of current status and button container is needed
    if request.method == "POST":
        if scenario.can_simulate():
            tasks.start_simulation(scenario)
        else:
            # edge case response when client side guard is not working or bypassed
            return HttpResponseForbidden(
                "Sie dürfen dieses Szenario nicht simulieren. Gründe hierfür sind das es bereits simuliert wurde, gerade simuliert wird, oder in der Warteschlange ist."
            )
        response = render(request, template_name=template_name, context=context)
        return response

    # only a partial response for the current status and button group is needed
    if request.GET.get("update_progress"):
        response = render(request, template_name=template_name, context=context)
        return response

    context |= get_home_context(user=request.user, scenario=scenario)
    es, flows, errors = tasks.db_to_energysystem(scenario, timezone.now())

    # group key -> {"title": str, "entries": {internal_id: (order, entry)}}
    # keyed by internal_id, so an instance is listed once per group
    # (e.g. an area with several components missing the same grid)
    groups: dict[tuple, dict] = group_errors(errors, scenario)
    context["model_errors"] = [
        {
            "title": group["title"],
            # oldest first, pk as tie breaker for items created in the same transaction
            "errors": [entry for _, entry in sorted(group["entries"].values(), key=lambda x: x[0])],
        }
        for group in groups.values()
    ]

    summaries = []
    for value in context["electric_components"].values():
        if not value:
            continue
        name = value[0]._meta.verbose_name
        if len(value) > 1:
            name = value[0]._meta.verbose_name_plural
        if getattr(value[0], "power_kw", None):
            label = f"{len(value)} {name} ({number_format(sum(x.power_kw for x in value if x.power_kw))} kW Gesamtleistung)"
        else:
            label = f"{len(value)} {name}"

        summaries.append(label)
    context["summaries"] = summaries

    if request.headers.get("HX-Request"):
        response = render(request, template_name=template_name, context=context)
        return response

    # Full page Render
    content = render_to_string(
        request=request,
        template_name=template_name,
        context=context,
    )
    context["modal_content"] = content
    return render(
        request,
        "ports/tool_base.html",
        context,
    )


def enetra_tool(request, scenario_internal_id: UUID):
    scenario = get_object_or_404(Scenario, internal_id=scenario_internal_id)
    debug_buttons = render_to_string("ports/partials/user_debug_buttons.html", {}, request)
    if settings.DEBUG:
        if not request.user.is_authenticated:
            # During development allow easy access to scenario_users
            return HttpResponse(
                "<div>To See this scenario you need to be logged in as a user of the project_group</div>"
                + debug_buttons
            )
        elif not has_authorization(scenario.project, request.user, "details"):
            return HttpResponse(
                f"Current user {request.user} has no details permission for the scenario"
                + debug_buttons
            )
    else:
        if not request.user.is_authenticated:
            return redirect(reverse("core:login"))
        elif not has_authorization(scenario.project, request.user, "details"):
            return HttpResponseForbidden()
    context = get_home_context(user=request.user, scenario=scenario)
    return render(request, "ports/tool_base.html", context)


@login_required()
def start_solver(request, scenario_internal_id: UUID):
    scenario = get_object_or_404(Scenario, internal_id=scenario_internal_id)
    if not has_authorization(scenario.project, request.user, "details"):
        return HttpResponseForbidden()
    # TODO: more permission needed to start solver task?
    # TODO: Raw request for simulation? Keep api? Check for "can_simulate"?
    celery_task = tasks.start_simulation(scenario)
    return JsonResponse({"celery_task_id": celery_task.task_id})


COMPARISON_COLORS = ["#3B82F6", "#4ADE80", "#FBBF24", "#F97316", "#A855F7", "#EC4899"]
# color for compared scenarios which are not technology scenarios
COMPARISON_FALLBACK_COLOR = "#94A3B8"


@dataclass
class ScenarioSummaryDisplay:
    """One row of the scenario comparison table: a scenario, its ScenarioSummary and
    display data
    """

    KPIS: ClassVar[dict[str, bool]] = {
        "co2_annual": True,
        "costs_energy_annual": True,
        "self_sufficiency": False,
        "costs_invest": True,
    }
    """ScenarioSummary field name -> True if a lower value is better"""

    scenario: Scenario
    summary: ScenarioSummary
    color: str | None = None
    """Color of the scenario in the comparison (None for the base scenario)"""
    best: set[str] = dataclass_field(default_factory=set)
    """KPIS keys for which this scenario has the best value of all compared scenarios"""
    target_date: datetime | None = None
    """Date at which the scenario reaches its target. TODO: not computed yet"""

    @property
    def costs_invest_thousands(self) -> float:
        """Investment costs in Tsd. €"""
        return self.summary.costs_invest / 1000

    @classmethod
    def mark_best_values(cls, displays: list["ScenarioSummaryDisplay"]):
        """Add the KPI name to `best` of the display(s) with the best value per KPI"""
        for kpi, lower_is_better in cls.KPIS.items():
            values = [v for d in displays if (v := getattr(d.summary, kpi)) is not None]
            if not values:
                continue
            best = min(values) if lower_is_better else max(values)
            for d in displays:
                if getattr(d.summary, kpi) == best:
                    d.best.add(kpi)


@login_required()
def scenario_comparison(request, project_internal_id: UUID):
    project = get_object_or_404(Project, internal_id=project_internal_id)
    if not project.scenario_set.exists():
        return HttpResponse("Es existieren noch keine Szenarios zum vergleichen")

    if not has_authorization(project, request.user, "details"):
        return HttpResponseForbidden()
    # which scenarios should be compared?
    # there is one base scenarios compared vs multiple other scenarios of the same project
    base_uuid = request.GET.get("base")
    if base_uuid:
        base_scenario = get_object_or_404(Scenario, project=project, internal_id=base_uuid)
    else:
        base_scenario = project.baseline_scenario()

    tech_scenarios = list(project.technology_scenarios())
    # uuids of scenarios to compare against
    n_uuids = request.GET.getlist("scenario")
    if n_uuids:
        n_scenarios = list(Scenario.objects.filter(project=project, internal_id__in=n_uuids))
    else:
        # compare vs the 4 technology scenario by default
        n_scenarios = tech_scenarios[:4]
    # make the defaults explicit in the URL. Only redirect if this adds missing params,
    # otherwise a project without technology scenarios would redirect forever
    if not base_uuid or (not n_uuids and n_scenarios):
        query = {
            "base": base_scenario.internal_id,
            "scenario": [s.internal_id for s in n_scenarios],
        }
        return redirect(reverse("ports:vergleich", args=[project.internal_id], query=query))

    # fixed color per technology scenario, so a scenario keeps its color across selections
    colors = {
        s.internal_id: COMPARISON_COLORS[i % len(COMPARISON_COLORS)]
        for i, s in enumerate(tech_scenarios)
    }

    # TODO: pass the scenario's result_data once scenario_summary computes real values
    base = ScenarioSummaryDisplay(base_scenario, scenario_summary(base_scenario, None))
    rows = [
        ScenarioSummaryDisplay(
            scenario,
            scenario_summary(scenario, None),
            color=colors.get(scenario.internal_id, COMPARISON_FALLBACK_COLOR),
        )
        for scenario in n_scenarios
    ]
    ScenarioSummaryDisplay.mark_best_values(rows + [base])

    # data for the Alpine scenario selection
    scenario_selection = {
        "all": [
            {"id": str(s.internal_id), "name": s.name, "color": colors[s.internal_id]}
            for s in tech_scenarios
        ],
        "selected": [str(s.internal_id) for s in n_scenarios],
    }

    # data for the Flächenübersicht map: areas of all compared scenarios and their metrics
    map_scenarios = [base] + rows
    map_areas = {
        display.scenario.internal_id: [
            area
            for area in display.scenario.area_set.filter(geom__isnull=False)
            # TODO: authorization for display area?
            if has_authorization(area, request.user, "view")
        ]
        for display in map_scenarios
    }
    area_map = {
        "features": areas_feature_collection(
            area for areas in map_areas.values() for area in areas
        ),
        "scenarios": [
            {
                "id": str(display.scenario.internal_id),
                "name": display.scenario.name,
                "color": display.color or COMPARISON_FALLBACK_COLOR,
                "is_base": display is base,
                # area internal_ids of this scenario. Others are shown greyed out
                "areas": [
                    str(area.internal_id) for area in map_areas[display.scenario.internal_id]
                ],
                "metrics": area_generation(
                    display.scenario, map_areas[display.scenario.internal_id]
                ),
            }
            for display in map_scenarios
        ],
    }

    context = dict(
        base=base,
        rows=rows,
        project=project,
        scenario_selection=scenario_selection,
        area_map=area_map,
    )
    response = render(request, "ports/szenarienvergleich.html", context)
    return response


@login_required()
def scenario_results(request, scenario_internal_id: UUID):
    scenario = get_object_or_404(Scenario, internal_id=scenario_internal_id)
    if not has_authorization(scenario.project, request.user, "details"):
        return HttpResponseForbidden()
    try:
        result = scenario.result
    except ObjectDoesNotExist as err:
        # scenario not simulated yet
        raise Http404() from err
    result_data = result.resultdata_set.all()
    areas = [
        area
        for area in scenario.area_set.filter(geom__isnull=False)
        if has_authorization(area, request.user, "view")
    ]

    def area_components(area: Area) -> dict:
        return {
            "components": {
                str(model_qs.model._meta.verbose_name): [
                    {
                        "name": c.name,
                        "power": c.power_kw,
                    }
                    for c in model_qs.order_by("id")
                ]
                for model_qs in area.get_all_components()
                # storage has no power_kw
                if model_qs.model is not Storage and model_qs.exists()
            }
        }

    area_map = {
        "features": areas_feature_collection(areas, extra_properties=area_components),
        "metrics": area_generation(scenario, areas),
    }
    grid_type_summaries: dict[str, GridTypeSummary] = dict()
    for grid_type in Grid.CarrierChoices:
        grids_of_type = scenario.grid_set.filter(carrier=grid_type)
        grid_internal_ids = grids_of_type.values("internal_id")
        grids: list[SingleGridSummary] = list()
        for grid in grids_of_type:
            if not has_authorization(grid, request.user, "view"):
                continue
            single_grid_summary = grid_summary(grid, result_data, grid_internal_ids)
            # None for stale result data
            if single_grid_summary is not None:
                grids.append(single_grid_summary)
        if grids:
            grid_type_summaries[grid_type] = merge_grid_summaries_and_add_percent(grids)

    # root grids of all carriers for the grid connection chart
    root_grids = [
        asdict(g) for summary in grid_type_summaries.values() for g in summary.grids if g.is_root
    ]

    timeindex = result_data.get(attribute="timeindex").value
    timeindex = [timezone.datetime.fromtimestamp(t).isoformat() for t in timeindex]

    context = {
        "scenario": scenario,
        "project": scenario.project,
        "result": result,
        "area_map": area_map,
        "root_grids": root_grids,
        "time": timeindex,
        "grid_type_summaries": grid_type_summaries,
    }
    return render(request, template_name="ports/ergebnisse.html", context=context)


class ObjectTemplatesView(View):
    """View which handles the CRUD for Templates

    This is not part of the details view, since Templates don't necessarily have a Scenario,
    and dont need to be bulk generated.
    This should make the implementation considerably easier in comparison to DetailsView
    """

    template = ""
    created = False
    Model: type[ItemTemplate] | None = None
    instance: ItemTemplate = None
    scenario: None | Scenario = None
    data: dict = {}

    def details_render(
        self,
        request,
        template_name,
        context=None,
        content_type=None,
        status=None,
        using=None,
    ):
        if request.headers.get("HX-Request"):
            return render(
                request=request,
                template_name=template_name,
                context=context,
                content_type=content_type,
                status=None,
                using=using,
            )
        # Details were requested directly, return full response
        else:
            content = render_to_string(
                request=request,
                template_name=template_name,
                context=context,
                using=using,
            )
            # Need to inject the scenario if a full page load is requested, maybe simply via query param
            # TODO: In this case authorization has to be added
            assert self.scenario, "Will not inject None scenario"
            context = get_home_context(user=request.user, scenario=self.scenario)
            context["sidebar_content"] = content
        return render(
            request,
            "ports/tool_base.html",
            context,
            content_type=content_type,
            status=status,
            using=using,
        )

    def get_basic_context(self, request, *args, **kwargs) -> dict:
        """Get context data which is used across request verbs"""
        context = {
            "Model": self.Model,
            "model_name": self.Model._meta.model_name,
            "internal_id": str(self.internal_id),
            "instance": self.instance,
            "scenario": self.scenario,
        }
        return context

    def setup_view(self, request, *args, **kwargs) -> None:
        self.Model = apps.get_model("ports", kwargs["model"])
        assert issubclass(self.Model, ItemTemplate)
        assert self.Model != EnergyCost

        self.data = request.GET
        if request.method == "POST":
            self.data = request.POST
        # These instances should be shown or posted.
        self.internal_id = self.data.get("internal_id")
        # NOTE: created is set through the url resolver
        if self.created:
            self.instance = None
        else:
            # TODO: for now only access for templatemanager
            try:
                self.instance = self.Model.objects.get(
                    manager=request.user, internal_id=self.internal_id
                )
            except ObjectDoesNotExist as err:
                raise Http404("This item does not exist for the user") from err

        self.Form = TemplateFormFactory(self.Model).bind_form(request.user, None)
        self.template = "ports/partials/detail_sidebar/detail_sidebar_component_template.html"

    @method_decorator(login_required)
    def dispatch(self, request, *args, **kwargs):
        # Instantiate the class with its fixed attributes
        self.setup_view(request, *args, **kwargs)

        # optional scenario. this can be used for a full rerender including scenarios
        self.scenario = None
        if sid := kwargs.get("scenario_internal_id"):
            self.scenario = Scenario.objects.select_related("project").get(internal_id=sid)
            if not has_authorization(self.scenario.project, request.user, "view"):
                response = HttpResponse("You are not allowed to VIEW this Project")
                return response

        self.context = self.get_basic_context(request, *args, **kwargs)
        if self.created:
            return self.create(request, *args, **kwargs)
        return super().dispatch(request, *args, **kwargs)

    def get(self, request, *args, **kwargs):
        initial = {}
        if self.instance is None:
            raise Http404("This item does not exist")
        match self.instance:
            case ElectricComponentTemplate() | StorageTemplate():
                pass
            case _:
                raise Http404("This model does not exist or is not implemented yet")

        self.context["form"] = self.Form(initial=initial, instance=self.instance)
        response = self.details_render(self.request, self.template, self.context)
        return response

    def create(self, request, *args, **kwargs):
        if self.instance:
            return HttpResponseBadRequest(
                b"The creation of an object is not possible with an instance"
            )
        if issubclass(self.Model, ElectricComponentTemplate) or self.Model == StorageTemplate:
            self.context["upload_form"] = TimeseriesUploadForm()
            count = self.Model.objects.filter(manager=request.user).count()
            self.instance = self.Model.objects.create(
                manager=request.user, name=f"{self.Model.verbose_name()} {count}"
            )
            self.Form = TemplateFormFactory(self.Model).bind_form(request.user, None)
            self.context["instance"] = self.instance
            self.context["internal_id"] = str(self.instance.internal_id)
            self.context["form"] = self.Form(
                instance=self.instance,
            )
        else:
            raise NotImplementedError(f"Implement the creation of this Model{self.Model.__name__}")

        self.context["item_templates"] = get_user_templates(request.user)
        for instance in self.context["item_templates"]:
            instance.selected = False
            if instance.id == self.instance.id:
                instance.selected = True

        response = self.details_render(self.request, self.template, self.context)

        return response

    def delete(self, request, *args, **kwargs):
        """Delete the instance, and replace the list item with a 'deleted' placeholder"""

        self.instance.delete()

        self.context["status"] = "deleted"
        response = self.details_render(
            self.request,
            "ports/partials/update_delete_create_scenario_item.html",
            self.context,
        )
        # Closing the sidebar could be made optional,
        # since deletes can happen from somewhere else than the detail-sidebar
        response["HX-Trigger"] = "hide-detail-sidebar"
        return response

    def post(self, request, *args, **kwargs):
        if not issubclass(self.Model, ElectricComponentTemplate) and self.Model != StorageTemplate:
            raise NotImplementedError(f"This model:{self.Model} is not implemented for posting yet")
        if not self.instance:
            return HttpResponseBadRequest(b"The patching of an object needs an instance")
        try:
            form = self.Form(data=request.POST, instance=self.instance)
            self.context["form"] = form
            if form.is_valid():
                with atomic():
                    self.instance = form.save()
                self.context["item"] = self.instance
                # refresh the form, with the newly created instance.
                form = self.Form(data=request.POST, instance=self.instance)
                self.context["form"] = form
                self.context["success"] = "Erfolgreich gespeichert"
            else:
                self.context["errors"] = ["An error occured", form.errors]
        except Exception:
            logger.error(traceback.format_exc())
            self.context["errors"] = ["An unexpected error occured"]

        self.context["item_templates"] = get_user_templates(request.user)
        response = self.details_render(self.request, self.template, self.context)
        return response


def get_user_templates(user):
    # Refetch the template list with the newly created item selected
    template_models = [
        cls
        for _, cls in inspect.getmembers(models, inspect.isclass)
        if issubclass(cls, ItemTemplate)
        and not issubclass(cls, ScenarioItem)
        and not cls._meta.abstract
    ]
    item_templates = []
    # add templates to  the home_context
    user = user
    for model in template_models:
        item_templates.extend(
            list(
                model.objects.filter(manager=user).annotate(
                    has_authorization=Value(True, output_field=BooleanField())
                )
            )
        )

    return sorted(item_templates, key=lambda x: (x._meta.model_name, x.name.lower()))


@login_required()
def user_template_list(request):
    """Return the list of user templates"""
    # Get all template Classes automatically. They are subclasses from ItemTemplate but not from ScenarioItem
    # Also Skip abstract classes
    context = {}
    context["item_templates"] = get_user_templates(request.user)
    context["swapOob"] = True
    context["selectedItem"] = None
    response = render(
        request, "ports/partials/komponenten_tab_panel.html#user-template-list", context
    )
    response["HX-Reswap"] = "none"
    return response


class DetailsView(View):
    """View which handles detail request for instances

    Handles get and post for single instances but also for batched instanced.
    """

    template = ""
    created = False
    multi = False
    scenario: Scenario | None = None
    Model: type[ScenarioItem] | None = None
    instance: ScenarioItem = None
    instances: Iterable[ScenarioItem] = []
    data: dict = {}

    def details_render(
        self,
        request,
        template_name,
        context=None,
        content_type=None,
        status=None,
        using=None,
    ):
        if request.headers.get("HX-Request"):
            return render(
                request=request,
                template_name=template_name,
                context=context,
                content_type=content_type,
                status=None,
                using=using,
            )
        # Details were requested directly, return full response
        else:
            content = render_to_string(
                request=request,
                template_name=template_name,
                context=context,
                using=using,
            )
            context = get_home_context(user=request.user, scenario=self.scenario)
            context["sidebar_content"] = content
        return render(
            request,
            "ports/tool_base.html",
            context,
            content_type=content_type,
            status=status,
            using=using,
        )

    def get_basic_context(self, request, *args, **kwargs) -> dict:
        """Get context data which is used across request verbs"""
        context = {
            "scenario": self.scenario,
            "Model": self.Model,
            "model_name": self.Model._meta.model_name,
            "internal_id": str(self.internal_id),
            "internal_ids": ",".join(self.internal_ids),
            "instance": self.instance,
            "instances": self.instances,
            "electric_models": [m for m in apps.get_models() if issubclass(m, ElectricComponent)],
        }

        if issubclass(self.Model, ElectricComponent):
            template_model = get_template_model(self.Model)
            context["templates"] = template_model.objects.filter(manager=request.user)

        for model in [m for m in apps.get_models() if issubclass(m, ScenarioItem)]:
            context[model._meta.object_name] = model
        return context

    def setup_view(self, request, *args, **kwargs) -> None:
        self.scenario = Scenario.objects.select_related("project").get(
            internal_id=kwargs["scenario_internal_id"]
        )
        self.Model = apps.get_model("ports", kwargs["model"])
        assert issubclass(self.Model, ScenarioItem) or issubclass(self.Model, ItemTemplate)
        self.data = request.GET
        if request.method == "POST":
            self.data = request.POST
            internal_ids = self.data.get("internal_ids", "").split(",")
        else:
            internal_ids = request.GET.getlist("internal_id") or self.data.get(
                "internal_ids", ""
            ).split(",")
        # These instances should be shown or posted.
        self.internal_ids = [] if internal_ids[0] == "" else internal_ids
        self.internal_id = self.data.get("internal_id")
        # NOTE: created is set through the url resolver
        self.multi = len(self.internal_ids) > 1
        if self.multi and self.internal_id:
            assert self.internal_id in self.internal_ids
        if self.created:
            pass
        elif self.multi:
            self.instances = self.Model.objects.filter(
                scenario=self.scenario, internal_id__in=self.internal_ids
            )
        elif not self.internal_ids and not self.internal_id:
            # Empty selection and nothing created
            return
        else:
            # Multi select with a single item selected behaves the same as single select
            self.internal_id = self.internal_id or self.internal_ids[0]
            self.internal_ids = []
            # NOTE: Can be None if the instance was deleted
            self.instance = self.Model.objects.filter(
                scenario=self.scenario, internal_id=self.internal_id
            ).first()
        self.Form = ScenarioItemFormFactory(
            self.Model,
            self.scenario,
            request.user,
            multi=self.multi,
            instance=self.instance,
        )
        self.template = self.get_template()

    def get_template(self) -> str:
        suffix = ""
        if self.multi:
            suffix = "_multi"
        if self.Model == Area:
            template = f"ports/partials/detail_sidebar/detail_sidebar_main{suffix}.html"
        elif self.Model == Grid:
            # grids are rendered directly as c-component
            template = "ports/partials/grid_form_modal.html"
        elif self.Model == Load:
            template = f"ports/partials/detail_sidebar/detail_sidebar_load_detail{suffix}.html"
        elif issubclass(self.Model, ElectricComponent):
            template = f"ports/partials/detail_sidebar/detail_sidebar_component{suffix}.html"
        else:
            raise NotImplementedError(f"{self.Model} is not implemented")
        return template

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            response = HttpResponse("You need to be authenicated to view this")
            return response
        assert isinstance(request.user, User)
        # Instantiate the class with its fixed attributes
        self.setup_view(request, *args, **kwargs)
        if not has_authorization(self.scenario.project, request.user, "view"):
            response = HttpResponse("You are not allowed to VIEW this Project")
            return response

        if not self.internal_ids and not self.internal_id and not self.created:
            # No item selected. Don't swap but hide the detail-sidebar. Ignore this if self.created
            response = HttpResponse()
            response["HX-Reswap"] = "none"
            response["HX-Trigger"] = "hide-detail-sidebar"
            return response
        self.context = self.get_basic_context(request, *args, **kwargs)
        if self.created:
            return self.create(request, *args, **kwargs)
        elif self.multi:
            if request.method == "POST":
                return self.multi_post(request, *args, **kwargs)
            if request.method == "GET":
                return self.multi_get(request, *args, **kwargs)
        if self.instance is None:
            return self.get_deleted(request, *args, **kwargs)

        return super().dispatch(request, *args, **kwargs)

    def get_area_context(self) -> dict:
        """Get the context for a single area detail view.

        Multi area views do not show their components
        """
        # pass queryset to frontend to create links to loads and energy components
        context = {}
        context["loads"] = Load.objects.filter(area=self.instance)
        models = [m for m in apps.get_models() if issubclass(m, ElectricComponent)]
        qs = list()
        for model in models:
            q = model.objects.filter(area=self.instance)
            qs.extend(list(q))
        context["energy_components"] = qs
        return context

    def get_deleted(self, request, *args, **kwargs):
        deleted_item = DeletedItem.objects.filter(
            scenario=self.scenario, internal_id=self.internal_id
        ).first()
        if deleted_item:
            response = self.details_render(
                self.request,
                "ports/partials/detail_sidebar/detail_deleted.html",
                self.context,
            )
            response["HX-Reselect"] = "unset"
            return response

        raise Http404("This instance does not exist")

    def get(self, request, *args, **kwargs):
        if not has_authorization(self.instance, request.user, "details"):
            return HttpResponse("You are not allowed to see details")

        initial = {}
        if self.Model not in [Area, Load, Grid] and not issubclass(self.Model, ElectricComponent):
            raise Http404("This model does not exist or is not implemented yet")
        if self.Model == Area:
            self.context |= self.get_area_context()
        elif self.Model == Grid:
            self.context |= self.get_grid_create_context(request, self.instance)

        elif issubclass(self.Model, ElectricComponent) or self.Model == Load:
            # nothing to do here
            # ElectricComponent does not reference other models and does not need
            # further data injected
            pass
        else:
            raise NotImplementedError("No template defined for this Model")

        # set form via get request queryparams
        for key, value in self.request.GET.dict().items():
            if key.startswith(SET_FIELD_PREFIX):
                initial[key[len(SET_FIELD_PREFIX) :]] = value

        template_data = {}
        if template_internal_id := request.GET.get(USE_TEMPLATE):
            template_data = generate_template_data(
                template_internal_id, self.Model, request.user, self.Form
            )
            for field, template_value in template_data.items():
                # mark the fields populated by the template for styling/indicating
                self.Form.base_fields[field].widget.attrs["data-template-value"] = template_value

        initial.update(template_data)
        self.context["form"] = self.Form(initial=initial, instance=self.instance)
        response = self.details_render(self.request, self.template, self.context)
        response["HX-Trigger"] = "map-redraw"
        return response

    def get_grid_create_context(self, request, instance: Grid | None = None) -> dict:
        """Helper to get the context to create the grid modal

        Unlike other views, the grid is only created after the save interaction and
        not created as an empty shell. This needs special handling in comparison to other
        detail views.
        Handles all cases,
        GET with instance (refresh)
        GET without instance (get create view)
        POST with instance (update)
        POST without instance (create)


        Returns only the dict of context. Do not mutate state of self to avoid confusion
        """
        context = {}
        create_context = {
            "title": "Neues Netz erstellen",
            "submit_label": "Netz erstellen",
            "submit_url": reverse(
                "ports:details_create",
                kwargs={
                    "scenario_internal_id": str(self.scenario.internal_id),
                    "model": "grid",
                },
            ),
        }
        if not instance:
            context |= create_context
        else:
            context |= {
                "title": "Netz bearbeiten",
                "submit_label": "Netz speichern",
                "submit_url": reverse(
                    "ports:details",
                    kwargs={
                        "scenario_internal_id": str(self.scenario.internal_id),
                        "model": "grid",
                    },
                    query={"internal_id": instance.internal_id},
                ),
            }

        context["dialog_id"] = "grid-modal"
        context["area_internal_ids"] = request.POST.get("area_internal_ids") or request.GET.get(
            "area_internal_ids", ""
        )
        return context

    def create(self, request, *args, **kwargs):
        if self.instance:
            return HttpResponseBadRequest(
                b"The creation of an object is not possible with an instance"
            )

        if not has_authorization(self.scenario.project, request.user, "details"):
            response = HttpResponseForbidden("You are not allowed to edit this Project.")
            return response

        # do NOT pass the request.POST directly into a query
        # which could lead to unauthorized injections
        # ScenarioItem.create_new sanitizes input for allowed attributes
        data = request.POST.dict()
        extra_trigger = None
        if self.Model == Area:
            new_instance = Area.create_new(self.scenario, request.user, **data)
            new_instance.save()
            # empty response. The update is triggered through the change_event
            # this streamlines the list updates, without having to consolidate two sources
            # of updates. All updates of the lists are done via
            # ports/partials/update_delete_create_scenario_item.html and changes_count
            return HttpResponse()
        elif self.Model == Grid:
            # validate the form if posted and create context for grid_modal
            initial = {}
            # set form via get request queryparams
            for key, value in self.request.GET.dict().items():
                if key.startswith(SET_FIELD_PREFIX):
                    initial[key[len(SET_FIELD_PREFIX) :]] = value
            form = self.Form(
                initial=initial, data=request.POST if request.method == "POST" else None
            )
            form_valid = form.is_valid()
            grid_context = self.get_grid_create_context(request, None)
            if request.method == "POST" and form_valid:
                area_internal_ids = [
                    i for i in request.POST.get("area_internal_ids", "").split(",") if i
                ]
                if area_internal_ids and not has_area_authorization_from_uuids(
                    area_internal_ids,
                    request.user,
                    "details",
                    scenario=self.scenario,
                    model=Area,
                ):
                    return HttpResponseForbidden("Sie haben keine Befugnis für diese Flächen")
                instance = form.save(commit=False)
                instance.manager = request.user
                instance.scenario = self.scenario
                instance.save()

                if area_internal_ids:
                    area_or_areas = Area.objects.filter(
                        scenario=self.scenario, internal_id__in=area_internal_ids
                    )
                    with atomic():
                        Grid.areas.through.objects.filter(
                            area__in=area_or_areas, grid__carrier=instance.carrier
                        ).delete()
                        instance.areas.add(*area_or_areas)
                    # Trigger a refresh of the area, so the selects contain the new grid
                    extra_trigger = f"refresh-{area_internal_ids[0]}"

                self.instance = instance
                self.context["instance"] = instance
                # grid form with an instance needs a different form than the create form
                self.Form = ScenarioItemFormFactory(
                    self.Model, self.scenario, request.user, instance=instance
                )
                form = self.Form(data=request.POST, instance=instance)

                # validate the form if posted and create context for grid_modal
                grid_context = self.get_grid_create_context(request, instance)

            self.context["form"] = form
            self.context |= grid_context

        elif self.Model == Load or issubclass(self.Model, ElectricComponent):
            # Handle single creation as well as creation from batch view
            area_internal_ids = self.request.POST.get("area_internal_ids").split(",")
            data["area_internal_ids"] = area_internal_ids
            # Check permissions for creation for all areas that are not managed by the request user
            has_permission = has_area_authorization_from_uuids(
                area_internal_ids,
                request.user,
                "details",
                scenario=self.scenario,
                model=Area,
            )
            if not has_permission:
                return HttpResponse(
                    "You dont have permission to create instances for all the selected areas"
                )

            new_items = self.Model.create_new(self.scenario, request.user, **data)
            self.multi = len(area_internal_ids) > 1
            self.Form = ScenarioItemFormFactory(
                self.Model,
                self.scenario,
                request.user,
                multi=self.multi,
            )
            self.instances = self.Model.objects.bulk_create(new_items)
            # Trigger the change event for the scenario
            assert self.instances[0]
            update_scenario_post_save(self.Model, self.instances[0])
            data = {}
            if not self.multi:
                self.instance = self.instances[0]
                self.instances = []
                self.instance.has_authorization = True
                self.context["instance"] = self.instance
                self.context["internal_id"] = str(self.instance.internal_id)
            else:
                # Template choice earlier works for direct instance access.
                # For creation this is decided here, since self.multi might have been overwritten
                self.template = self.get_template()
                self.context["instances"] = self.instances
                for item in self.instances:
                    item.has_authorization = True

                self.context["instance"] = None
                self.context["internal_ids"] = ",".join(
                    [str(x.internal_id) for x in self.instances]
                )
                data = {"internal_ids": self.context["internal_ids"]}
                self.context["area_internal_ids"] = ",".join(area_internal_ids)

            self.context["form"] = self.Form(
                initial=data,
                instance=self.instance,
            )
        else:
            raise NotImplementedError(f"Implement the creation of this Model{self.Model.__name__}")

        self.context["created"] = True
        response = self.details_render(self.request, self.template, self.context)
        triggers = ["map-redraw"]
        if extra_trigger:
            triggers.append(extra_trigger)
        response["HX-Trigger"] = ", ".join(triggers)
        return response

    def delete(self, request, *args, **kwargs):
        if not has_authorization(self.scenario.project, request.user, "details"):
            response = HttpResponseForbidden("You are not allowed to edit this Project.")
            return response
        if not has_authorization(self.instance, request.user, "delete"):
            response = HttpResponse("You are not allowed to delete")
            response["HX-Reselect"] = "unset"
            response["HX-Reswap"] = "innerHTML"
            return response

        to_be_deleted = get_items_to_be_deleted([self.instance])
        deleted = []

        for item in to_be_deleted:
            deleted.append(DeletedItem.from_scenario_item(item))

        with atomic():
            DeletedItem.objects.bulk_create(deleted)
            self.instance.delete()
            if hasattr(self.instance, "area"):
                # the area containing this element has no way of knowing that elements inside of it
                # were removed. by saving it, the state of it will be seen as stale and updated on the next refresh
                self.instance.area.save()
            self.instance.scenario.items_updated_at = timezone.now()
            self.instance.scenario.save(update_fields=["items_updated_at"])
            models.publish_change(self.instance.scenario.id)

        self.context["status"] = "deleted"
        response = self.details_render(
            self.request,
            "ports/partials/update_delete_create_scenario_item.html",
            self.context,
        )
        response["HX-Trigger"] = "map-redraw, hide-detail-sidebar"
        return response

    def multi_get(self, request, *args, **kwargs):
        if self.instance:
            return HttpResponseBadRequest(
                b"The fetching of multiple objects is not possible with a single instance"
            )

        if not has_area_authorization_from_uuids(
            self.internal_ids, request.user, "details", self.scenario, self.Model
        ):
            response = HttpResponse("You are not allowed to VIEW all of these items")
            response["HX-Reselect"] = "unset"
            response["HX-Reswap"] = "innerHTML"
            return response

        if self.Model == Area or issubclass(self.Model, ElectricComponent):
            merged_data = merge_instances_data(self.instances)
            template_data = {}
            if template_internal_id := request.GET.get(USE_TEMPLATE):
                template_data = generate_template_data(
                    template_internal_id, self.Model, request.user, self.Form
                )
                for field, template_value in template_data.items():
                    # mark the fields populated by the template for styling/indicating
                    self.Form.base_fields[field].widget.attrs["data-template-value"] = (
                        template_value
                    )

            merged_data.update(template_data)
            merged_data["internal_ids"] = ",".join(self.internal_ids)

            form = self.Form(initial=merged_data)
            self.context["form"] = form
            return self.details_render(self.request, self.template, self.context)
        elif self.Model == Load:
            merged_data = merge_instances_data(self.instances)

            self.context["area_internal_ids"] = ",".join(
                str(y)
                for y in (
                    Area.objects.filter(
                        id__in=[x.area_id for x in self.context["instances"]]
                    ).values_list("internal_id", flat=True)
                )
            )

            merged_data["internal_ids"] = ",".join(self.internal_ids)
            form = self.Form(initial=merged_data)
            self.context["form"] = form
            return self.details_render(self.request, self.template, self.context)

        raise NotImplementedError(f"Multi Get not implemented for {self.Model.__name__}")

    def multi_post(self, request, *args, **kwargs):
        if self.Model not in [Area, Load] and not issubclass(self.Model, ElectricComponent):
            raise NotImplementedError("This model is not implemented for multi posting yet")
        if self.instance:
            return HttpResponseBadRequest(
                b"The patching of multiple objects is not possible with an instance"
            )

        if not has_authorization(self.scenario.project, request.user, "details"):
            response = HttpResponseForbidden("You are not allowed to edit this Project.")
            return response

        if not has_area_authorization_from_uuids(
            self.internal_ids, request.user, "details", self.scenario, self.Model
        ):
            response = HttpResponse("You are not allowed to change all of these items")
            response["HX-Reselect"] = "unset"
            response["HX-Reswap"] = "innerHTML"
            return response
        try:
            form = self.Form(data=request.POST)
            self.context["form"] = form
            if form.is_valid():
                self.context["instances"] = form.save()
                self.context["success"] = "Erfolgreich gespeichert"
            else:
                self.context["errors"] = ["An error occured", form.errors]
        except Exception:
            self.context["errors"] = ["An unexpected error occured"]
            traceback.print_exc()

        if self.Model == Load or issubclass(self.Model, ElectricComponent):
            # Multi post request for Load needs references to areas
            self.context["area_internal_ids"] = ",".join(
                str(y)
                for y in (
                    Area.objects.filter(
                        id__in=[x.area_id for x in self.context["instances"]]
                    ).values_list("internal_id", flat=True)
                )
            )
        self.context["update"] = True

        response = self.details_render(self.request, self.template, self.context)
        response["HX-Trigger"] = "map-redraw"
        return response

    def post(self, request, *args, **kwargs):
        if self.Model not in [Area, Load, Grid] and not issubclass(self.Model, ElectricComponent):
            raise NotImplementedError("This model is not implemented for posting yet")
        if not self.instance:
            return HttpResponseBadRequest(b"The patching of an object needs an instance")

        if not has_authorization(self.scenario.project, request.user, "details"):
            response = HttpResponseForbidden("You are not allowed to edit this Project.")
            return response

        if not has_authorization(self.instance, request.user, "details"):
            response = HttpResponse("You are not allowed to change this item")

            response["HX-Reselect"] = "unset"
            response["HX-Reswap"] = "innerHTML"
            return response
        try:
            form = self.Form(data=request.POST, instance=self.instance)
            if self.Model == Area:
                self.context |= self.get_area_context()
            elif self.Model == Grid:
                self.context |= self.get_grid_create_context(request, self.instance)

            self.context["form"] = form
            if form.is_valid():
                instance = form.save()
                self.instance = instance
                self.context["instance"] = instance

                #  refresh the form, with the newly created instance.
                # this removes items such as timeseries which were selectable since they reflected the current state
                # generally the users should only see timeseries which he has access to
                form.scope_querysets()

                self.context["form"] = form

                self.context["success"] = "Erfolgreich gespeichert"
            else:
                self.context["errors"] = ["An error occured", form.errors]
        except Exception:
            logger.error(traceback.format_exc())
            self.context["errors"] = ["An unexpected error occured"]

        self.context["update"] = True
        response = self.details_render(self.request, self.template, self.context)
        response["HX-Trigger"] = "map-redraw"
        return response


def create_project(request):
    if not request.user.is_authenticated:
        return HttpResponse("Not allowed")
    context = {}
    context["id"] = "project-create-modal"
    if request.method == "POST":
        form = CreateProjectForm(
            data=request.POST, template_queryset=get_template_scenarios(request.user)
        )
        success = False
        if form.is_valid():
            success = True
            try:
                with atomic():
                    new_project = form.save(commit=False)
                    new_project.manager = request.user
                    new_project.save()

                    scenario = form.cleaned_data["template_scenario_internal_id"]

                    if scenario:
                        new_scenario = duplicate_scenario(scenario, request.user)
                    else:
                        new_scenario = Scenario(manager=request.user, name="Basis-Szenario")

                    new_scenario.project = new_project
                    new_scenario.save()
                    ec, created = EnergyCost.get_or_create_for_scenario(new_scenario)

                    # FIXME: If a scenario is copied into a new project, all users should have access to the new project
                    # Must make sure not to overwrite area access to new scenario/project manager
                    # Setup Group Permissions and add user to group
                    group = Group.objects.create(name=new_project.group_name())
                    # Group is allowed to view generic and details of Project object
                    assign_perm("view", group, new_project)
                    assign_perm("details", group, new_project)
                    request.user.groups.add(group)
                    # User has permissions for areas, but only for generic "data" areas, other areas keep their manager
                    areas = Area.objects.filter(
                        scenario=new_scenario, manager__username=settings.DATA_USER
                    )
                    areas.update(manager=request.user)
                    assign_perm("details", request.user, areas)
            except:  # noqa
                # something inside the transaction failed
                success = False
                context["errors"] = ["Ein unerwarteter Fehler ist aufgetreten."]
        else:
            context["errors"] = form.errors
        context["form"] = form
        context["success"] = success
    return render(request, "core/partials/create_project.html", context)


def create_scenario(request, scenario_internal_id: UUID):
    """Create copy based on other scenario"""
    if not request.user.is_authenticated:
        return HttpResponse("Not allowed")
    scenario = get_object_or_404(Scenario, internal_id=scenario_internal_id)

    if not has_authorization(scenario.project, request.user, "details"):
        return HttpResponse("Not allowed")
    context = {"id": "scenario-create-modal", "project": scenario.project}
    if request.method == "POST":
        form = CreateScenarioForm(data=request.POST, base_scenario=scenario, user=request.user)
        success = form.is_valid()
        if success:
            new_scenario = form.save()
            EnergyCost.get_or_create_for_scenario(new_scenario)
            redirect_url = reverse("ports:home", query={"internal_id": new_scenario.internal_id})
            context["redirect_url"] = redirect_url
        else:
            context["errors"] = form.errors
        context["form"] = form
        context["success"] = success

    return render(request, "ports/partials/create_scenario_modal.html", context)


@ensure_project_rights
def remove_project_user(
    request: HttpRequest, project_internal_id: UUID, email: str, project: Project
) -> HttpResponse:
    """Remove a user from a project's group, delete their content within the
    project, and clean up any now-orphaned object permissions."""
    # only superusers and project managers can remove users for now
    if not request.user.is_superuser and project.manager != request.user:
        return HttpResponseForbidden("Not Allowed")
    group = Group.objects.get(name=project.group_name())
    user = get_object_or_404(User, email=email)
    remove_user_content(project, user)
    group.user_set.remove(user)
    # clean up stale permissions, e.g. user permission or group permission
    # on deleted items
    clean_orphan_obj_perms()
    return JsonResponse({"status": "success", "message": "User removed"}, status=200)


def remove_user_content(project: Project, user: User) -> None:
    """Delete all ScenarioItem-derived content the user manages within the project."""
    port_models = apps.get_app_config("ports").get_models()
    # NOTE: LoadTemplate deletion cascades Load Deletion
    # TODO: If ChangedItem or DeletedItem should ever store sensitive information they need to be deleted too
    for Model in port_models:
        if not issubclass(Model, ScenarioItem):
            continue
        Model.objects.filter(scenario__project=project, manager=user).delete()


def remove_project_invite(request: HttpRequest, signed_invite_id: str) -> HttpResponse:
    """Delete a pending (not-yet-accepted) invite, identified by its signed id."""
    invite_id = int(signing.loads(signed_invite_id, salt="invite_id"))
    # assert permission
    invite = Invite.objects.get(id=invite_id)

    # for now only project manager and superusers see delete links in
    # project user management
    internal_id = invite.payload["project_internal_id"]
    project = Project.objects.get(internal_id=internal_id)
    if not request.user.is_superuser and request.user != project.manager:
        return HttpResponseForbidden("Not Allowed")
    invite.delete()
    return JsonResponse({"status": "success", "message": "Invite removed"}, status=200)


class ApiView(View):
    """This view handles crud for non ScenarioItems and 'special' methods like duplication

    Handle delete and duplicate for Project and Scenario, returning JSON responses.
    Action enhances dispatch to more options than request methods/verbs.
    Should only be used if request does not own its own template, e.g. single buttons in different context
    """

    action = None
    ALLOWED_MODELS = (Project, Scenario, Grid, Timeseries)

    def dispatch(self, request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse(
                {"success": False, "message": "Authentication required"}, status=401
            )
        try:
            self.Model = apps.get_model("ports", kwargs["model"])
        except LookupError:
            return JsonResponse(
                {"success": False, "message": f"Unknown model: {kwargs['model']}"},
                status=400,
            )
        if self.Model not in self.ALLOWED_MODELS:
            return JsonResponse(
                {
                    "success": False,
                    "message": "Dieses Model unterstützt diese Funktion nicht.",
                },
                status=400,
            )
        if self.Model == Grid and self.action != "remove_carrier":
            # Grid crud is done in the details view
            return JsonResponse(
                {
                    "success": False,
                    "message": "Dieses Model unterstützt diese Funktion nicht.",
                },
                status=400,
            )

        if self.action == "remove_carrier":
            scenario_internal_id = kwargs["scenario_internal_id"]
            scenario = Scenario.objects.get(internal_id=scenario_internal_id)
            if not has_authorization(scenario.project, request.user, "details"):
                return JsonResponse(
                    {"success": False, "message": "Authorization required"}, status=403
                )
            return self.remove_carrier(request, *args, **kwargs, scenario=scenario)

        filter = {"internal_id": kwargs["internal_id"]}
        if kwargs.get("scenario_internal_id"):
            filter["scenario__internal_id"] = kwargs["scenario_internal_id"]
        self.instance = get_object_or_404(self.Model, **filter)
        is_authorized = self._check_permission(request)
        if not is_authorized:
            return JsonResponse({"success": False, "message": "Authorization required"}, status=403)

        if self.action == "duplicate":
            return self.duplicate(request, *args, **kwargs)
        return super().dispatch(request, *args, **kwargs)

    def remove_carrier(self, *args, scenario, **kwargs):
        if self.Model != Grid:
            return JsonResponse({"success": False, "message": "Model not supported"}, status=400)
        area_internal_ids = [
            i for i in self.request.POST.get("area_internal_ids", "").split(",") if i
        ]
        carrier = self.request.POST.get("carrier")
        if not area_internal_ids or carrier not in Grid.CarrierChoices.values:
            return JsonResponse({"success": False, "message": "Invalid parameters"}, status=200)
        if not has_area_authorization_from_uuids(
            area_internal_ids,
            self.request.user,
            "details",
            scenario=scenario,
            model=Area,
        ):
            return JsonResponse({"success": False, "message": "Authorization required"}, status=403)
        Grid.areas.through.objects.filter(
            area__scenario=scenario,
            area__internal_id__in=area_internal_ids,
            grid__carrier=carrier,
        ).delete()
        response = JsonResponse({"success": True, "message": "Removed"}, status=200)
        # Trigger a refresh of the multi detail sidebar, keyed off the first selected area
        response["HX-Trigger"] = f"refresh-{area_internal_ids[0]}"
        return response

    def _check_permission(self, request):
        is_authorized = False
        match self.instance:
            case Project():
                is_authorized = has_authorization(self.instance, request.user, "details")
            case Scenario():
                is_authorized = has_authorization(self.instance.project, request.user, "details")
            case _:
                is_authorized = has_authorization(
                    self.instance.scenario.project, request.user, "details"
                )
                is_authorized = (
                    has_authorization(self.instance, request.user, "details") and is_authorized
                )
        return is_authorized

    def post(self, request, *args, **kwargs):
        match self.instance:
            case Project():
                form = ChangeProjectForm(data=request.POST, instance=self.instance)
            case Scenario():
                form = ChangeScenarioForm(data=request.POST, instance=self.instance)
            case _:
                return JsonResponse(
                    {"success": False, "message": "Model not supported"}, status=400
                )

        if form.is_valid():
            with atomic():
                form.save()
            return JsonResponse({"success": True, "message": "Changed"}, status=200)
        return JsonResponse({"success": False, "message": form.errors.as_text()}, status=200)

    def delete(self, request, *args, **kwargs):
        match self.instance:
            case Scenario():
                if self.instance.project.scenario_set.count() == 1:
                    return JsonResponse(
                        {
                            "success": False,
                            "message": "not allowed to delete the last scenario",
                        },
                        status=400,
                    )
            case Timeseries():
                if Load.objects.filter(timeseries=self.instance).exists():
                    return JsonResponse(
                        {
                            "success": False,
                            "message": "Zeitreihe wird noch von einer Last verwendet",
                        },
                        status=400,
                    )
            case Project():
                pass
            case _:
                return JsonResponse(
                    {"success": False, "message": "Model not supported"}, status=400
                )

        try:
            with atomic():
                if isinstance(self.instance, ScenarioItem):
                    DeletedItem.from_scenario_item(self.instance).save()
                self.instance.delete()
            success = True
        except:  # noqa
            success = False
        response = JsonResponse({"success": success, "message": "Deleted"}, status=200)
        if success and isinstance(self.instance, Timeseries):
            response["HX-Trigger"] = ", ".join(
                [
                    f"refresh-template-{internal_id}"
                    for internal_id in Load.objects.filter(
                        scenario=self.instance.scenario
                    ).values_list("internal_id", flat=True)
                ]
            )
        return response

    def duplicate(self, request, *args, **kwargs):
        try:
            if self.Model == Project:
                self.instance.internal_id = uuid4()
                self.instance.name += " (Dupliziert)"

                with atomic():
                    new_instance = duplicate_project(self.instance)
            else:
                with atomic():
                    new_instance = duplicate_scenario_with_permissions(self.instance, request.user)
            if request.GET.get("rename"):
                # if the extra param rename is used, return a view with opened rename
                # instead of the json response
                params = request.GET.copy()
                params["rename"] = new_instance.internal_id
                response = HttpResponse()
                current_url = urlsplit(request.headers["HX-Current-URL"]).path
                response["HX-Location"] = f"{current_url}?{params.urlencode()}"
                response["HX-Reswap"] = "outerHTML"
                response["HX-Retarget"] = ".toolbar-content-container "
                response["HX-Reselect"] = ".toolbar-content-container "
                return response

            return JsonResponse(
                {
                    "success": True,
                    "message": f"{new_instance.name} created",
                    "internal_id": str(new_instance.internal_id),
                },
                status=201,
            )
        except:  # noqa
            traceback.print_exc()
            return JsonResponse({"success": False, "message": "Duplicating failed"}, status=400)


@login_required()
@require_http_methods(["GET", "POST"])
def timeseries_upload(request, scenario_internal_id: UUID):
    scenario = get_object_or_404(Scenario, internal_id=scenario_internal_id)
    if not has_authorization(scenario.project, request.user, "details"):
        return HttpResponseForbidden("Sie haben keine Befugnis für dieses Projekt")

    FormClass = TimeseriesUploadForm.bind_form(request.user, scenario)
    is_get = request.method == "GET"
    initial = request.GET.dict() if is_get else {}
    if is_get:
        file_form = FormClass(initial=initial)
    else:
        file_form = FormClass(request.POST, request.FILES, initial=initial)

    if is_get:
        context = dict(scenario=scenario, form=file_form)
        return render(
            request, template_name="ports/partials/timeseries_upload_modal.html", context=context
        )

    updated = []
    if file_form.is_valid():
        with atomic():
            timeseries = file_form.save()
            now = timezone.now()
            loads = file_form.cleaned_data["from_instances"]
            for load in loads:
                load.timeseries = timeseries
                load.updated_user = request.user
                load.updated_at = now
                updated.append(load)
            if updated:
                Load.objects.bulk_update(
                    updated, fields=["timeseries", "updated_at", "updated_user"]
                )
                update_scenario_post_save(Load, updated[0])
    response = render(
        request,
        "ports/partials/timeseries_upload_modal.html",
        {
            "form": file_form,
            "scenario": scenario,
        },
    )
    if updated:
        response["HX-Trigger"] = ",".join(
            [f"refresh-template-{load.internal_id}" for load in loads]
        )
    return response


@login_required()
def timeseries_change(request, scenario_internal_id: UUID, internal_id: UUID):
    scenario = get_object_or_404(Scenario, internal_id=scenario_internal_id)
    timeseries = get_object_or_404(Timeseries, scenario=scenario, internal_id=internal_id)
    is_authorized = has_authorization(
        scenario.project, request.user, "details"
    ) and has_authorization(timeseries, request.user, "details")
    if not is_authorized:
        return HttpResponseForbidden("Sie haben keine Befugnis für diese Funktion")

    hx_trigger = None
    if request.method == "POST":
        form = ChangeTimeseriesForm(request.POST, instance=timeseries)
        if form.is_valid():
            form.instance.updated_user = request.user
            form.save()
            hx_trigger = ", ".join(
                [
                    f"refresh-template-{internal_id}"
                    for internal_id in timeseries.load_set.all().values_list(
                        "internal_id", flat=True
                    )
                ]
            )

    else:
        form = ChangeTimeseriesForm(instance=timeseries)

    context = {"scenario": scenario, "ts": timeseries, "form": form}
    response = render(request, "ports/partials/timeseries_change_modal.html", context)
    if hx_trigger:
        response["HX-Trigger"] = hx_trigger
    # let all loads now of changed loads
    return response


@login_required()
@require_http_methods(["GET", "POST"])
def energy_cost(request, scenario_internal_id: UUID):
    scenario = get_object_or_404(Scenario, internal_id=scenario_internal_id)
    if not has_authorization(scenario.project, request.user, "details"):
        return HttpResponseForbidden("Sie haben keine Befugnis für diese Funktion")

    instance, created = EnergyCost.get_or_create_for_scenario(scenario)
    if created and request.method == "GET":
        logger.warning(
            "Created energy cost on get request. This can happen for old scenarios, but in general, get requests should not trigger db mutations."
        )
    if request.method == "POST":
        form = EnergyCostForm.bind_form(request.user, scenario)(request.POST, instance=instance)
        if form.is_valid():
            form.save()
    else:
        form = EnergyCostForm(instance=instance)

    context = {"scenario": scenario, "form": form}
    return render(request, "ports/partials/energiekosten.html", context)


def api_timeseries(request, scenario_internal_id: UUID, internal_id: UUID):
    """Return a Timeseries as JSON. Only accessible to the timeseries's manager."""
    if not request.user.is_authenticated:
        return HttpResponse(b"You need to be logged in to use this function", status=401)
    scenario = get_object_or_404(Scenario, internal_id=scenario_internal_id)
    timeseries = get_object_or_404(Timeseries, scenario=scenario, internal_id=internal_id)
    if request.user != timeseries.manager and not request.user.is_superuser:
        return HttpResponseForbidden(b"You are not authorized for this function")

    data = {
        "internal_id": str(timeseries.internal_id),
        "scenario_internal_id": str(scenario.internal_id),
        "name": timeseries.name,
        "description": timeseries.description,
        "timeseries": timeseries.timeseries,
        "spec_load": timeseries.spec_load,
        "created_at": timeseries.created_at.isoformat(),
        "updated_at": timeseries.updated_at.isoformat(),
    }
    return JsonResponse(data)


# from /django/forms/models.py
def model_to_dict_w_internal_id(instance, fields=None, exclude=None):
    """Patches the model_to_dict function to return internal_ids instead of ids
    Return a dict containing the data in ``instance`` suitable for passing as
    a Form's ``initial`` keyword argument.

    ``fields`` is an optional list of field names. If provided, return only the
    named.

    ``exclude`` is an optional list of field names. If provided, exclude the
    named from the returned dict, even if they are listed in the ``fields``
    argument.
    """
    opts = instance._meta
    data = {}
    for f in chain(opts.concrete_fields, opts.private_fields, opts.many_to_many):
        if not getattr(f, "editable", False):
            continue
        if fields is not None and f.name not in fields:
            continue
        if exclude and f.name in exclude:
            continue

        value = f.value_from_object(instance)
        if f.is_relation and value is not None and has_internal_id(f.related_model):
            if f.many_to_many:
                # value_from_object returns the related instances
                value = [related.internal_id for related in value]
            else:
                related_instance = getattr(instance, f.name)
                value = related_instance.internal_id if related_instance else None
        data[f.name] = value
    return data


def has_internal_id(model) -> bool:
    try:
        model._meta.get_field("internal_id")
    except FieldDoesNotExist:
        return False
    return True


def serialize_string_default(
    data,
):
    if isinstance(data, dict):
        output = dict()
        for key, value in data.items():
            if not isinstance(key, str | int | float | bool | None):
                key = str(key)
            output[key] = serialize_string_default(value)
        return output
    elif data.__class__.__name__ == "Series":
        return [x if not isnan(x) else "NaN" for x in data]
    elif data == float("inf") or data == float("-inf"):
        return "infinity"
    elif isnan(data):
        return "NaN"
    else:
        return data


def isnan(val):
    try:
        return np.isnan(val)
    except TypeError:
        return False
