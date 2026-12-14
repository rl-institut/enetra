// Polygon map, shared by the results and comparison views (and later the editor).
// Requires leaflet.js and static/js/map_utils.js.
//
// Usage:
//   const map = new BaseMap(el, {
//     cartoApiToken,
//     style:   (feature, state) => ({...}),       // Leaflet path options. state: {selected, dimmed}
//     tooltip: (feature) => html | null,          // shown on hover
//     popup:   (feature) => html | Node | null,   // shown on click, evaluated on click
//     legendTemplate: 'area-map-legend',          // id of a <c-area-map.legend> template
//   });
//   map.setFeatures(featureCollection);           // GeoJSON polygons, feature.id must be set
//   map.restyle();                                // re-evaluate style/tooltip, e.g. after a metric change
//
// Further options (see the defaults in the constructor):
//   label / labelOpacity    text label at the polygon's centroid
//   markers                 (feature) => (html | Node)[], icons spread horizontally over the polygon
//   labelMinZoom            labels and markers only below this zoom on hover (null: always shown)
//   selectable              false: no own selection and map clicks are not suppressed, e.g. when
//                           the selection is managed outside the map
//   shouldOpenPopup         (domEvent) => bool, e.g. skip popups on modifier clicks
//   order                   (feature) => number, higher is drawn on top
//   mapOptions / tileOptions  passed to L.map / addBaseTiles (e.g. maxBounds, minZoom)
//
// Events dispatched on the container (bubbling):
//   map:feature-click     detail: {id, feature, originalEvent}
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
            shouldOpenPopup: () => true,
            label: feature => feature.properties?.name,
            labelOpacity: () => 1,
            markers: null,
            labelMinZoom: null,
            selectable: true,
            order: null,
            fallbackView: { center: [52.537, 13.335], zoom: 15 },
            legendTemplate: null,
            mapOptions: {},
            tileOptions: {},
            ...options,
        };
        this.entries = new Map();  // feature id -> {id, feature, poly, label, markers}
        this.selectedId = null;
        this._legend = null;
        this._cleanups = [];

        this.map = L.map(this.container, { zoomControl: true, ...this.options.mapOptions });
        addBaseTiles(this.map, this.options.cartoApiToken, this.options.tileOptions);
        this.group = L.featureGroup().addTo(this.map);
        // labels and markers of all features. Removed from the map below labelMinZoom
        this.labels = L.layerGroup();
        // labels and markers of the hovered feature while `labels` is hidden
        this.hoverLabels = L.layerGroup().addTo(this.map);
        this._updateLabelVisibility();
        this.map.on('zoomend', () => this._updateLabelVisibility());
        this.map.on('click', () => this.select(null));
        this.container._baseMap = this;
    }

    /** Replace all features. Only Polygons are drawn. */
    setFeatures(featureCollection, { fit = true } = {}) {
        this.group.clearLayers();
        this.labels.clearLayers();
        this.hoverLabels.clearLayers();
        this.entries.clear();
        this.selectedId = null;

        for (const feature of featureCollection.features) {
            if (feature.geometry?.type !== 'Polygon') continue;
            const coords = lngLatToLatLng(feature.geometry.coordinates[0]);
            const entry = {
                id: String(feature.id), feature, poly: L.polygon(coords).addTo(this.group), label: null, markers: [],
            };
            const text = this.options.label?.(feature);
            if (text) {
                entry.label = addAreaLabel(this.labels, coords, text);
                // the label element is recreated when it is shown again (zoom, hover)
                entry.label.on('add', () => setLabelOpacity(entry.label, entry.labelOpacity ?? 1));
            }
            entry.markers = this._addMarkers(coords, entry.poly, this.options.markers?.(feature) ?? []);
            this._bindHoverLabels(entry);
            entry.poly.on('click', ev => this._onFeatureClick(entry, ev));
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

    /** Re-evaluate style, label opacity, tooltip and drawing order of all features. */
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
            this._bindContent(entry.poly, 'Tooltip', this.options.tooltip?.(entry.feature), { sticky: true });
        }
        if (this.options.order) {
            // layers are only rendered once the map has a view: order them afterwards
            this.map.whenReady(() => {
                [...this.entries.values()]
                    .sort((a, b) => this.options.order(a.feature) - this.options.order(b.feature))
                    .forEach(entry => entry.poly.bringToFront());
            });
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

    _onFeatureClick(entry, ev) {
        if (this.options.selectable) {
            // keep the map click from deselecting again
            L.DomEvent.stopPropagation(ev);
        }
        this.map.closePopup();
        this._dispatch('map:feature-click', { id: entry.id, feature: entry.feature, originalEvent: ev.originalEvent });
        if (this.options.selectable) this.select(this.selectedId === entry.id ? null : entry.id);
        const content = this.options.popup?.(entry.feature);
        if (content && this.options.shouldOpenPopup(ev.originalEvent)) {
            L.popup().setLatLng(ev.latlng).setContent(content).openOn(this.map);
        }
    }

    /** Non-interactive icons in a row across the middle of the polygon (80 % of its width). */
    _addMarkers(coords, poly, contents) {
        if (!contents.length) return [];
        // poly.getCenter() needs a map view, which is not set before the first fit(); same result
        const [centerLat, centerLng] = centroid(coords);
        const bounds = poly.getBounds();
        const span = (bounds.getEast() - bounds.getWest()) * 0.8;
        const delta = span / contents.length;
        return contents.map((html, i) => L.marker([centerLat, centerLng - span / 2 + delta / 2 + i * delta], {
            icon: L.divIcon({ className: '', html, iconSize: [0, 0], iconAnchor: [0, 0] }),
            interactive: false,
        }).addTo(this.labels));
    }

    _entryLabels(entry) {
        return entry.label ? [entry.label, ...entry.markers] : entry.markers;
    }

    /** While labels are hidden (zoomed out), show the labels of the hovered feature. */
    _bindHoverLabels(entry) {
        const labels = this._entryLabels(entry);
        if (!labels.length) return;
        // moving between the polygon and its own labels (which sit above it) is not leaving,
        // otherwise the labels would be removed and re-added constantly
        const isOwnElement = el => !!el && (
            entry.poly.getElement()?.contains(el) || labels.some(label => label.getElement()?.contains(el))
        );
        const hide = evt => {
            if (isOwnElement(evt.relatedTarget)) return;
            this.hoverLabels.clearLayers();
        };
        entry.poly.on('mouseover', () => {
            if (this.map.hasLayer(this.labels)) return;
            labels.forEach(label => label.addTo(this.hoverLabels));
        });
        entry.poly.on('mouseout', e => hide(e.originalEvent));
        labels.forEach(label => label.on('add', () => label.getElement()?.addEventListener('mouseleave', hide)));
    }

    _updateLabelVisibility() {
        const minZoom = this.options.labelMinZoom;
        const show = minZoom === null || this.map.getZoom() >= minZoom;
        const onMap = this.map.hasLayer(this.labels);
        if (show && !onMap) {
            // a label can only be on the map once: release the hover labels first
            this.hoverLabels.clearLayers();
            this.labels.addTo(this.map);
        } else if (!show && onMap) {
            this.map.removeLayer(this.labels);
        }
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
