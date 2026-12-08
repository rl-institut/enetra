// General javascript functionality contained to tool_base.html

// HX-inserted elements can animate on entrance. This is useful for showing changes/creation
// of elements. When changing the view via tab can retrigger the animation. This is unwanted behaviour
// This forces the animation to not retrigger
document.addEventListener("animationend", (event) => {
    if (!event.target.classList.contains('animate-once')) return;
    event.target.classList.add("!animate-none")

})


function rerouteServerEventsToElement(url) {
    // create a sse connection with the server. The server responds with events and messages,
    // which trigger events the dom can listen too
    const event_source = htmx.createEventSource(url);
    event_source.addEventListener("scenario_changed", e => {
        console.log('Received a change event through SSE')
        document.body.dispatchEvent(
            new CustomEvent("scenario_changed", {
                detail: e.data
            })
        );
    });
}

// Stop insertion of elements which should be unique
document.addEventListener("htmx:oobBeforeSwap", (event) => {
    // when inserting oob via beforeend or similar methods, the fragment is a dom element
    // when inserting via outerHTML its a fragment, which does not carry a dataset.
    // in this case the firstchild carries it
    const frag = event.detail.fragment;
    const el = frag instanceof DocumentFragment ? frag.firstElementChild : frag;
    // Check if the event has a uniqueid identifier
    const uniqueid = el.dataset?.uniqueid;
    if (!uniqueid) return;
    // If the unique id already exists in the dom prevent the swap, else return early
    if (document.getElementById(uniqueid)) {
        event.detail.shouldSwap = false;
        console.log("non unique swap prevented")
    }
})

// Stop insertion of stale elements.
document.addEventListener("htmx:oobBeforeSwap", (event) => {
  // when inserting oob via beforeend or similar methods, the fragment is a dom element
  // when inserting via outerHTML its a fragment, which does not carry a dataset.
  // in this case the firstchild carries it
  const frag = event.detail.fragment;
  const el = frag instanceof DocumentFragment ? frag.firstElementChild : frag;
  // Check if the event has a uniqueid identifier
  const updatedat = el.dataset?.updatedat;
  if (!updatedat) return;
  const id = el.id;
  const oldEl = document.getElementById(id);
  if (!oldEl) return;
  const oldTs = Number(oldEl.dataset.updatedat);
  const newTs = Number(updatedat);
  const isPush = "push" in el.dataset;
  // isPush is true when its an sse update (not user initiated)
  // only swap sse updates if their update time is fresher than the currently rendered state
  // when the user requested the fetch (isPush==false) we also swap in content with the same updatetime.
  // The user might have messed with inputs and wants to restore them
  const shouldSwap = isPush ? newTs > oldTs : newTs >= oldTs;
  if (!shouldSwap) {
    console.log("Stale swap prevented");
    event.detail.shouldSwap = false;
  }
});

// oob-swaps which include inputs might want to preserve their frontend state.
// E.g. a checked input with label foo is replaced oob with a checkbox with an adjusted label foobar
// If the checkbox state was not part of the request, the server can not serve the input in the ckecked / unchecked state it was in. An standard htmx function hx-preserve exists but does not allow changing anything about the element, e.g. styling or disabled status. This is needed though to
// properly change the input based on permission state (disable input when user is not authorized)
// A more minimal approach than hx-preserve is to restore inputs value/checked status only.
// changing other attributes like disabled is still possible
document.addEventListener("htmx:oobBeforeSwap", (event) => {
    const fragment = event.detail.fragment;
    fragment.querySelectorAll("[preserve-val]").forEach(newEl => {
        if (!newEl.id) return;
        const oldEl = document.getElementById(newEl.id);
        if (oldEl) {
            newEl.value = oldEl.value;
            newEl.checked = oldEl.checked;
        }
    });
})

// Cotton list items used to be individual Alpine components (x-data + x-effect per row) just to
// dispatch these window events when (de)selected.Now the (c-list.index) delegates all input
// handling to a single listener and calls this helper directly instead.
function dispatchItemSelection(value, isSelected) {
    if (!value) return;
    window.dispatchEvent(new CustomEvent((isSelected ? 'item-selected-' : 'item-unselected-') + value, { detail: { value } }));
}

// The list indicates what is shown in the detailSidebar. Therefore the should only be a single
// selection active at a time. this function handles deselecting other Lists
function deselectOtherLists(element) {
    const all_lists = document.querySelectorAll('.cotton-list');
    const this_list = element.closest('.cotton-list')
    all_lists.forEach((list) => {
        if (list == this_list) return;
        list.dispatchEvent(new CustomEvent("deselect-all"))
    }
    )
}

function hideOtherDropDown(selector) {
    const this_element = document.querySelector(selector);
    const all_lists = document.querySelectorAll('.drop-down');
    all_lists.forEach((list) => {
        if (list == this_element) return;
        list.dispatchEvent(new CustomEvent("hide"))
    }
    )
};


// make child selects of a div with class=="make-select2" select2 elements
document.addEventListener("htmx:afterSettle", (event) => {
    // fires on the swapped in elements. Search these elements for select2
    const root = event.target;
    initSelect2(root);
}
);

// make child selects of a div with class=="make-select2" select2 elements
document.addEventListener("DOMContentLoaded", () => {
    const root = document;
    initSelect2(root);
}
);

function initSelect2(root) {
    const els = [...root.querySelectorAll('.make-select2')];
    if (root.matches?.('.make-select2')) els.unshift(root);   // root itself may match
    els.forEach(el => {
        // Search only the direct children, so there are not unintended select2
        const select_el = el.querySelector(':scope > select');
        $(select_el)?.select2({ width: "100%" })
    });

}

// give some functionality to c-list.items. since there might be hundreds, beeing efficient here improves render times
// this makes list items disptach the appropriate getdetails event as well as listen to select events
document.addEventListener("DOMContentLoaded", () => {
    const list_items = document.querySelectorAll(".cotton-list-item ")
    list_items.forEach((el) => addListItemFunctionality(el))
}
)

document.addEventListener("htmx:afterSwap", (event) => {
    const el = event.target;
    var list_items;
    if (el.classList.contains("cotton-list-item")) {
        list_items = [el]
    }
    else {
        list_items = el.querySelectorAll(".cotton-list-item ")
    }
    list_items.forEach((el) => addListItemFunctionality(el))
})

document.addEventListener("htmx:oobBeforeSwap", (event) => {
    const el = event.target;
    var list_items;
    if (el.classList.contains("cotton-list-item")) {
        list_items = [el]
    }
    else {
        list_items = el.querySelectorAll(".cotton-list-item ")
    }
    list_items.forEach((el) => addListItemFunctionality(el))
})

function addListItemFunctionality(el) {
    if (el._added_list_item_func) return;

    function onclick() {
        if (event.target instanceof HTMLInputElement) el.dispatchEvent(new CustomEvent('getdetails', { bubbles: true }));
    }
    el.onclick = onclick;
    const internal_id = el.querySelector('input').value;
    console.assert(internal_id);
    window.addEventListener("select-instance-" + internal_id, () => { el.click(); })
    el._added_list_item_func = true
}

document.addEventListener('alpine:init', () => {
    Alpine.store('templates', {
        values: {},
        urls: {},
    });
})

function addAutoCalcSolarPower(el_spec_power, el_power_installed, el_surface_area_installed) {
    // set the values of the installed power when changing the installed area and vice versa.
    // changing the specific power, prioritizes changing the power if an area is given
    // highlights the changed element and shows a short hint below it
    const labelOf = (el) => document.querySelector(`label[for="${el.id}"]`)?.textContent.trim()
        ?? el.closest(".group")?.querySelector("label")?.firstChild?.textContent.trim()
        ?? el.name;

    function applyHighlight(el, source_el) {
        // restart the animation if it is still running
        el.classList.remove("autofill-highlight");
        void el.offsetWidth;
        el.classList.add("autofill-highlight");
        el.addEventListener("animationend", () => el.classList.remove("autofill-highlight"), { once: true });

        // place the hint after the input wrapper (input + unit), fall back to directly after the input
        const anchor = el.closest(".relative") ?? el;
        anchor.parentElement.querySelector(":scope > .autofill-hint")?.remove();
        const hint = document.createElement("p");
        hint.className = "autofill-hint text-[12px] text-cyan-700";
        hint.setAttribute("role", "status");
        hint.textContent = `↻ Automatisch berechnet aus „${labelOf(source_el)}“`;
        hint.addEventListener("animationend", () => hint.remove(), { once: true });
        anchor.after(hint);
    }

    function setCalculated(el, value, source_el) {
        el.value = Number.isFinite(value) ? +value.toFixed(4) : "";
        // keep alpine state (template changed/unchanged indicator) in sync. "input" does not
        // retrigger the "change" listeners below, so no feedback loop
        el.dispatchEvent(new Event("input", { bubbles: true }));
        applyHighlight(el, source_el);
    }

    el_power_installed.addEventListener("change", (event) => {
        if (el_spec_power.value) {
            setCalculated(el_surface_area_installed, event.target.value / (el_spec_power.value / 1000), event.target);
        }
    })
    el_surface_area_installed.addEventListener("change", (event) => {
        if (el_spec_power.value) {
            setCalculated(el_power_installed, event.target.value * (el_spec_power.value / 1000), event.target);
        }
    })
    el_spec_power.addEventListener("change", (event) => {
        const spec_power_value = event.target.value;
        if (spec_power_value && el_surface_area_installed.value) {
            setCalculated(el_power_installed, (spec_power_value / 1000) * el_surface_area_installed.value, event.target);
        } else if (spec_power_value && el_power_installed.value) {
            setCalculated(el_surface_area_installed, el_power_installed.value / (spec_power_value / 1000), event.target);
        }
    })

}

function toggle_visible_cotton_list(container) {
    // gets the list.index container and toggles the visible inputs
    // this can be used for component toggles too, if some adjustments to map highlighting are made
    // (components do not have map highlighting yet)
    //
    // make sure the list is in bulkMode
    if (!Alpine.$data(container).isBulkMode) {
        return
    }

    var visible_items = [...container.querySelectorAll('input')].filter(e => e.checkVisibility());
    let ids = [...visible_items].map((x) => x.value)

    var event = new CustomEvent('map-bulk-toggle-highlight', { detail: { value: ids } });
    window.dispatchEvent(event);
    visible_items.forEach(element => {
        element.checked = !element.checked;
    });
    let selected = Array.from(container.querySelectorAll('input:checked')).map((i) => i.value);
    // let the alpine element know what items are selected
    Alpine.$data(container).selected = selected;
    htmx.trigger(container, 'getdetails');
}

function selectInstanceOrFetch(internal_id, url, target) {
    // List items listen to select-instance-<internal_id> (see addListItemFunctionality), selecting
    // them also updates the list and map state. Items without a list item (e.g. grids) get their
    // details fetched directly into target instead.
    const input = document.querySelector(`.cotton-list-item-input[value="${internal_id}"]`);
    if (input?.closest(".cotton-list-item")?._added_list_item_func) {
        window.dispatchEvent(new CustomEvent("select-instance-" + internal_id));
        return;
    }
    if (target === "#detailSidebar") window.dispatchEvent(new CustomEvent("show-detail-sidebar"));
    htmx.ajax("GET", url, { target: target, swap: "innerHTML scroll:top" });
}
