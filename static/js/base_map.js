// Read-only polygon map, shared by the results and comparison views.
// Requires leaflet.js and static/js/map_utils.js.
//
// Usage:
//   const map = new BaseMap(el, {
//     cartoApiToken,
//     style:   (feature, state) => ({...}),       // Leaflet path options. state: {selected, dimmed}
//     tooltip: (feature) => html | null,          // shown on hover
//     popup:   (feature) => html | Node | null,   // shown on click, evaluated on click
//     label / labelOpacity                        // text label at the polygon's centroid
//     legendTemplate: 'area-map-legend',          // id of a <c-area-map.legend> template
//     minZoom / maxZoom / center / zoom           // zoom range and initial view
//     maxBounds                                   // panning limit, default: Germany with padding
//   });
//   map.setFeatures(featureCollection);           // GeoJSON polygons, feature.id must be set
//   map.restyle();                                // re-evaluate style/tooltip, e.g. after a metric change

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
            minZoom: 8,
            maxZoom: 18,
            // initial view, kept when there are no features. As in the editor (getCenter in
            // map-interface-enetra.js, getZoom in cotton/map_container.html)
            center: [52.5381, 13.3322],
            zoom: 16,
            // panning limit: Germany (47.3-55.1°N, 5.9-15.0°E) with ~2-4° padding
            maxBounds: [[45, 2], [57, 19]],
            legendTemplate: null,
            ...options,
        };
        this.entries = new Map();  // feature id -> {id, feature, poly, label, labelOpacity}
        this.selectedId = null;
        this._legend = null;
        this._cleanups = [];

        const { minZoom, maxZoom, maxBounds, center, zoom } = this.options;
        this.map = L.map(this.container, {
            zoomControl: true, minZoom, maxZoom, maxBounds, maxBoundsViscosity: 1.0, center, zoom,
        });
        addBaseTiles(this.map, this.options.cartoApiToken, { minZoom, maxZoom });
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
            if (text) {
                entry.label = addAreaLabel(this.labels, coords, text);
                // labels are only rendered once the map has a view: apply the opacity then
                entry.label.on('add', () => setLabelOpacity(entry.label, entry.labelOpacity ?? 1));
            }
            entry.poly.on('click', ev => this._onFeatureClick(entry, ev));
            this.entries.set(entry.id, entry);
        }
        this.restyle();
        if (fit) this.fitToElements();
    }

    /** Re-evaluate style, label opacity and tooltip of all features. */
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
                entry.labelOpacity = state.selected ? 1 : state.dimmed ? opacity * 0.5 : opacity;
                setLabelOpacity(entry.label, entry.labelOpacity);
            }
            this._setTooltip(entry.poly, this.options.tooltip?.(entry.feature));
        }
    }

    /** Select a feature by id, null to deselect. */
    select(id) {
        id = id === null ? null : String(id);
        if (id === this.selectedId) return;
        this.selectedId = id;
        this.restyle();
    }

    /** Zoom to all features (same name and behavior as MyMap.fitToElements in create_map.js). */
    fitToElements() {
        const bounds = this.group.getBounds();
        if (bounds.isValid()) this.map.fitBounds(bounds);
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

    _onFeatureClick(entry, ev) {
        // keep the map click from deselecting again
        L.DomEvent.stopPropagation(ev);
        this.map.closePopup();
        this.select(this.selectedId === entry.id ? null : entry.id);
        const content = this.options.popup?.(entry.feature);
        if (content) {
            L.popup().setLatLng(ev.latlng).setContent(content).openOn(this.map);
        }
    }

    _setTooltip(layer, content) {
        if (content) {
            if (layer.getTooltip()) layer.setTooltipContent(content);
            else layer.bindTooltip(content, { sticky: true });
        } else if (layer.getTooltip()) {
            layer.unbindTooltip();
        }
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
