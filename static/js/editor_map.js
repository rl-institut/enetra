// Editor map of the tool view (replaces MyMap of the former create_map.js).
// Requires leaflet.js, leaflet-geoman.js, turf, static/js/map_utils.js, static/js/base_map.js and
// static/js/editor_features.js.
//
// The map state lives in the DOM (see editor_features.js); the map is redrawn from it on
// `map-redraw` / `map-redraw-sync` / `geom-changed`. Polygons of the edit layer are editable with
// geoman. Accepted edits are reported via `map-elements-edited` on the map container, new
// polygons via `some-map-element-created` (handled in map-events-interface.js).

function debounce(func, timeout = 300) {
    let timer;
    return (...args) => {
        clearTimeout(timer);
        timer = setTimeout(() => func(...args), timeout);
    };
}

/** Path style of a map element by its layer name (https://leafletjs.com/reference.html#path-option) */
function editorStyle(layerName) {
    if (layerName.includes('edit')) return { color: '#ea580c', fillColor: '#fdba74', dashArray: '8,5', fillOpacity: 0.45, weight: 2 }; // orange: active editing
    if (layerName.includes('selected')) return { color: '#0284c7', fillColor: '#7dd3fc', fillOpacity: 0.45, weight: 2 }; // sky blue: selected
    if (layerName.includes('open')) return { color: '#059669', fillColor: '#6ee7b7', fillOpacity: 0.40, weight: 2 }; // emerald: open area
    return { color: '#4f46e5', fillColor: '#a5b4fc', fillOpacity: 0.45, weight: 2 }; // indigo: building / default
}

class EditorMap extends BaseMap {
    static Mode = Object.freeze({
        EDIT: 'edit',
        ROTATE: 'rotate',
        MOVE: 'move',
    });

    /**
     * @param {HTMLElement|string} container map element or its id
     * @param {object} options BaseMap options plus
     *   domContainer: element or id of the geometry container (see editor_features.js)
     *   layerNames / editLayer: layer names, default EDITOR_LAYER_NAMES / EDITOR_EDIT_LAYER
     *   debug: log timings
     */
    constructor(container, options = {}) {
        const editorOptions = {
            domContainer: 'geom_forms_container',
            layerNames: EDITOR_LAYER_NAMES,
            editLayer: EDITOR_EDIT_LAYER,
            debug: false,
            ...options,
        };
        super(container, {
            // the selection is managed by the lists / Alpine map store, clicks go to the turf handler
            selectable: false,
            label: null,
            labelMinZoom: 18,
            // no hovers, popups or icons while editing, they get in the way
            style: feature => editorStyle(feature.properties.layer),
            popup: feature => this.isEditing ? null : this._dom.popups[feature.id],
            markers: feature => this.isEditing ? [] : this._dom.markers[feature.id] ?? [],
            shouldOpenPopup: ev => !(ev.shiftKey || ev.ctrlKey || ev.altKey || ev.metaKey),
            ...editorOptions,
            // merged, so passing e.g. only maxBounds keeps the default view
            mapOptions: { center: [52.5381, 13.3322], zoom: 16, ...options.mapOptions },
            tileOptions: { minZoom: 5, maxZoom: 18, ...options.tileOptions },
        });
        this.isEditing = false;
        this.editingMode = EditorMap.Mode.EDIT;
        this._dom = { popups: {}, markers: {} };
        this._vertexHistory = [];
        this._lastLayerState = new Map();

        this._initGeoman();
        this._bindEditorEvents();

        const debouncedDraw = debounce(() => this.drawElements(), 10);
        this.listen(document, 'alpine:initialized', () => this.drawElements());
        this.listen(document, 'map-redraw', debouncedDraw);
        this.listen(document, 'map-redraw-sync', () => this.drawElements());
        this.listen(document, 'geom-changed', debouncedDraw);
    }

    _log(...args) {
        if (this.options.debug) console.log(...args);
    }

    /** Redraw all map elements from the DOM. */
    drawElements() {
        const start = performance.now();
        this._dom = editorFeaturesFromDom(this.options.domContainer, this.options.layerNames);
        const features = this._dom.features.features;
        this.isEditing = features.some(f => f.properties.layer === this.options.editLayer);
        this._vertexHistory = [];
        this._lastLayerState = new Map();

        this.map.pm.removeControls();
        this.setFeatures(this._dom.features, { fit: false });
        for (const entry of this.entries.values()) {
            // used by map-events-interface.js (layer.id: geom input) and the turf click handler
            entry.poly.id = entry.id;
            entry.poly.key = entry.feature.properties.key;
            entry.poly.geojson = entry.feature.geometry;
        }
        this.editLayers().forEach(layer => this._enableEditing(layer));
        if (this.isEditing !== this.map.pm.controlsVisible()) this.map.pm.toggleControls();
        this._log(`drawElements() took ${(performance.now() - start).toFixed(1)}ms for ${features.length} geometries`);
    }

    /** Polygons of the edit layer. */
    editLayers() {
        return [...this.entries.values()]
            .filter(entry => entry.feature.properties.layer === this.options.editLayer)
            .map(entry => entry.poly);
    }

    fitToElements() {
        // keep the current view if there is nothing to show
        if (this.entries.size > 0) this.fit();
    }

    setMode(mode) {
        console.assert(Object.values(EditorMap.Mode).includes(mode), 'Invalid mode');
        this.editingMode = mode;
        this.drawElements();
    }

    /** Discard unsaved changes of the edited polygon. */
    disableDraw() {
        this.map.pm.disableDraw();
        this.drawElements();
    }

    /** Report the edit layer's geometries, so they are written to their inputs. */
    dispatchLayerChanges(event) {
        this._dispatch('map-elements-edited', { layers: this.editLayers(), originalEvent: event });
    }

    finishDraw(event) {
        if (this.map.pm.Draw.Polygon.enabled()) {
            this.map.pm.Draw.Polygon._finishShape();
        }
        this.dispatchLayerChanges(event);
    }

    undoLastNode() {
        if (this.map.pm.Draw.Polygon.enabled()) {
            // private method which is usually exposed via button
            this.map.pm.Draw.Polygon._removeLastVertex();
            return;
        }
        if (this._vertexHistory.length === 0) return;
        const { layer, latlngs } = this._vertexHistory.pop();
        layer.setLatLngs(latlngs);
        this._lastLayerState.set(layer, this._cloneLatLngs(latlngs));
        layer.pm.disable();
        layer.pm.enable({ allowEditing: true });
    }

    _enableEditing(layer) {
        if (this.editingMode === EditorMap.Mode.ROTATE) {
            layer.pm.enableRotate();
        } else if (this.editingMode === EditorMap.Mode.MOVE) {
            layer.pm.enableLayerDrag();
        } else {
            layer.pm.enable({ allowEditing: true });
            this._lastLayerState.set(layer, this._cloneLatLngs(layer.getLatLngs()));
            layer.on('pm:vertexadded', this._onVertexChange, this);
            layer.on('pm:vertexremoved', this._onVertexChange, this);
            layer.on('pm:markerdragend', this._onVertexChange, this);
        }
    }

    _cloneLatLngs(latlngs) {
        // handles ring like polygons (during editing)
        return latlngs.map(ring => ring.map(ll => L.latLng(ll.lat, ll.lng)));
    }

    _onVertexChange(e) {
        const layer = e.layer;
        const before = this._lastLayerState.get(layer);
        if (before) this._vertexHistory.push({ layer, latlngs: before });
        this._lastLayerState.set(layer, this._cloneLatLngs(layer.getLatLngs()));
    }

    _initGeoman() {
        this.map.pm.addControls({
            position: 'topright',
            drawMarker: false,
            drawPolyline: false,
            drawRectangle: false,
            drawPolygon: false,
            drawCircle: false,
            drawText: false,
            drawCircleMarker: false,
            editMode: false,
            dragMode: false,
            cutPolygon: false,
            removalMode: false,
            rotateMode: false,
        });
        // custom names, editMode and rotateMode would collide with the default buttons.
        // pm-labeled: show the title as visible text next to the button (see input.css)
        const buttons = [
            ['moveModeCustom', 'Fläche verschieben', 'leaflet-pm-icon-drag', () => this.setMode(EditorMap.Mode.MOVE)],
            ['rotatelModeCustom', 'Fläche drehen', 'leaflet-pm-icon-rotate', () => this.setMode(EditorMap.Mode.ROTATE)],
            ['editModeCustom', 'Flächenknoten editieren', 'leaflet-pm-icon-edit', () => this.setMode(EditorMap.Mode.EDIT)],
            ['cancelEditModeCustom', 'Letzte Änderung rückgängig machen', 'leaflet-pm-icon-delete', () => this.disableDraw()],
            ['saveCurrentChanges', 'Änderungen speichern', 'leaflet-pm-icon-polygon', () => this.finishDraw()],
        ];
        for (const [name, title, icon, onClick] of buttons) {
            this.map.pm.Toolbar.createCustomControl({
                name, title, onClick, block: 'custom', className: `${icon} pm-labeled `, toggle: false,
            });
        }
        // german default help/tool texts
        this.map.pm.setLang('de');
    }

    _bindEditorEvents() {
        this.listen(document, 'finish-create-polygon', () => this.finishDraw());
        this.listen(document, 'stop-create-polygon', () => this.disableDraw());

        this.map.on('pm:create', event => {
            this._dispatch('some-map-element-created', { layer: event.layer, originalEvent: event });
            event.layer.remove();
            document.dispatchEvent(new CustomEvent('map-redraw'));
        });

        // all elements under the cursor get the click, also overlapping ones
        this.map.on('click', e => {
            const point = turf.point([e.latlng.lng, e.latlng.lat]);  // turf uses [lng, lat]
            for (const entry of this.entries.values()) {
                if (!turf.booleanPointInPolygon(point, entry.poly.geojson)) continue;
                const key = entry.poly.key;
                // list items listen to select-instance-<key> and toggle their state accordingly
                const type = e.originalEvent.shiftKey ? 'map-layer-shift-clicked' : 'select-instance-' + key;
                document.dispatchEvent(new CustomEvent(type, { detail: { value: key }, bubbles: true }));
            }
        });
    }
}
