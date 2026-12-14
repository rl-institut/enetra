// Read-only polygon map, shared by the results and comparison views.
// Requires leaflet.js and static/js/map_utils.js.
//
// Usage:
//   const map = new BaseMap(el, {
//     cartoApiToken,
//     style:   (feature, state) => ({...}),   // Leaflet path options. state: {selected, dimmed}
//     tooltip: (feature) => html | null,      // shown on hover
//     popup:   (feature) => html | Node | null,  // shown on click
//     legendTemplate: 'area-map-legend',        // id of a <c-area-map.legend> template
//   });
//   map.setFeatures(featureCollection);       // GeoJSON polygons, feature.id must be set
//   map.restyle();                            // re-evaluate style/tooltip/popup, e.g. after a metric change
//
// Events dispatched on the container (bubbling):
//   map:feature-click     detail: {id, feature}
//   map:selection-change  detail: {id}        (id null when deselected)

class BaseMap {
    static DEFAULT_STYLE = Object.freeze({
        color: '#3388ff', weight: 2, opacity: 1, fillColor: '#3388ff', fillOpacity: 0.2, dashArray: null,
    });
    static SELECTED_STYLE = Object.freeze({ color: '#5B21B6', weight: 4 });

    constructor(container, options = {}) {
        this.container = typeof container === 'string' ? document.getElementById(container) : container;
        this.options = {
            cartoApiToken: '',
            style: () => ({}),
            tooltip: null,
            popup: null,
            label: feature => feature.properties?.name,
            labelOpacity: () => 1,
            selectable: true,
            fallbackView: { center: [52.537, 13.335], zoom: 15 },
            legendTemplate: null,
            ...options,
        };
        this.entries = new Map();  // feature id -> {id, feature, poly, label}
        this.selectedId = null;
        this._legend = null;
        this._cleanups = [];

        this.map = L.map(this.container, { zoomControl: true });
        addBaseTiles(this.map, this.options.cartoApiToken);
        this.group = L.featureGroup().addTo(this.map);
        this.labels = L.layerGroup().addTo(this.map);
        this.map.on('click', () => this.select(null));
        this.container._baseMap = this;
    }

    /** Replace all features. Only Polygons are drawn. */
    setFeatures(featureCollection, { fit = true } = {}) {
        this.group.clearLayers();
        this.labels.clearLayers();
        this.entries.clear();
        this.selectedId = null;

        for (const feature of featureCollection.features) {
            if (feature.geometry?.type !== 'Polygon') continue;
            const coords = lngLatToLatLng(feature.geometry.coordinates[0]);
            const entry = { id: String(feature.id), feature, poly: L.polygon(coords).addTo(this.group), label: null };
            const text = this.options.label?.(feature);
            if (text) entry.label = addAreaLabel(this.labels, coords, text);
            entry.poly.on('click', ev => {
                L.DomEvent.stopPropagation(ev);
                // the map click (which closes popups) is suppressed; close it here. An own popup
                // of this feature opens afterwards, its handler is registered after this one
                this.map.closePopup();
                this._dispatch('map:feature-click', { id: entry.id, feature });
                if (this.options.selectable) this.select(this.selectedId === entry.id ? null : entry.id);
            });
            this.entries.set(entry.id, entry);
        }
        this.restyle();
        if (fit) this.fit();
    }

    /** Change options (e.g. style, tooltip) and redraw. */
    configure(options) {
        Object.assign(this.options, options);
        this.restyle();
    }

    /** Re-evaluate style, label opacity, tooltip and popup of all features. */
    restyle() {
        for (const entry of this.entries.values()) {
            const state = {
                selected: this.selectedId === entry.id,
                dimmed: this.selectedId !== null && this.selectedId !== entry.id,
            };
            let style = { ...BaseMap.DEFAULT_STYLE, ...this.options.style(entry.feature, state) };
            if (state.selected) style = { ...style, ...BaseMap.SELECTED_STYLE };
            else if (state.dimmed) style.fillOpacity *= 0.6;
            entry.poly.setStyle(style);

            if (entry.label) {
                const opacity = this.options.labelOpacity(entry.feature);
                setLabelOpacity(entry.label, state.selected ? 1 : state.dimmed ? opacity * 0.5 : opacity);
            }
            this._bindContent(entry.poly, 'Tooltip', this.options.tooltip?.(entry.feature), { sticky: true });
            this._bindContent(entry.poly, 'Popup', this.options.popup?.(entry.feature));
        }
    }

    /** Select a feature by id, null to deselect. */
    select(id) {
        id = id === null ? null : String(id);
        if (id === this.selectedId) return;
        this.selectedId = id;
        this.restyle();
        this._dispatch('map:selection-change', { id });
    }

    /** Zoom to all features, or to the fallback view if there are none. */
    fit() {
        const bounds = this.group.getBounds();
        if (bounds.isValid()) this.map.fitBounds(bounds, { padding: [20, 20] });
        else this.map.setView(this.options.fallbackView.center, this.options.fallbackView.zoom);
    }

    /**
     * Show a legend in the bottom right corner, null to remove it.
     * Rendered from the `legendTemplate` option (see templates/cotton/area_map/legend.html).
     * @param {{title: string, items: {color: string, label: string}[]} | null} legend
     */
    setLegend(legend) {
        this._legend?.remove();
        this._legend = null;
        if (!legend?.items?.length) return;
        const el = cloneTemplate(this.options.legendTemplate);
        if (!el) {
            console.warn('BaseMap: legendTemplate not found:', this.options.legendTemplate);
            return;
        }
        setFields(el, { title: legend.title ?? '' });
        const itemTemplate = el.querySelector('template[data-item-template]');
        const itemsContainer = el.querySelector('[data-items]');
        for (const item of legend.items) {
            const row = cloneTemplate(itemTemplate);
            setFields(row, { label: item.label });
            row.querySelector('[data-field="swatch"]').style.backgroundColor = item.color;
            itemsContainer.append(row);
        }
        const control = L.control({ position: 'bottomright' });
        control.onAdd = () => el;
        this._legend = control.addTo(this.map);
    }

    /** addEventListener which is removed again on destroy(). */
    listen(target, type, handler) {
        target.addEventListener(type, handler);
        this._cleanups.push(() => target.removeEventListener(type, handler));
    }

    destroy() {
        this._cleanups.forEach(fn => fn());
        this._cleanups = [];
        this.map.remove();
        delete this.container._baseMap;
    }

    _bindContent(layer, kind, content, options) {
        // kind: 'Tooltip' | 'Popup'
        if (content) {
            if (layer[`get${kind}`]()) layer[`set${kind}Content`](content);
            else layer[`bind${kind}`](content, options);
        } else if (layer[`get${kind}`]()) {
            layer[`unbind${kind}`]();
        }
    }

    _dispatch(type, detail) {
        this.container.dispatchEvent(new CustomEvent(type, { detail, bubbles: true }));
    }
}

/**
 * Build a map in the element with the given id, and rebuild it whenever an htmx swap replaces
 * that element (e.g. when <main> is swapped).
 * @param {string} containerId
 * @param {(el: HTMLElement) => BaseMap | null} build
 * @returns {() => BaseMap | null} getter for the current instance
 */
function mountMap(containerId, build) {
    let instance = null;
    let mountedOn = null;
    const mount = () => {
        const el = document.getElementById(containerId);
        if (!el || el === mountedOn) return;
        instance?.destroy();
        mountedOn = el;
        instance = build(el);
    };
    mount();
    document.body.addEventListener('htmx:afterSettle', mount);
    return () => instance;
}
