// Reads the editor map's state from the DOM (replaces getGeoJsons/getPopUps/getMarkers of the
// former map-interface-enetra.js).
//
// Every map element is a `.map-draw-element` (templates/cotton/map_element/index.html) inside the
// geometry container. Alpine sets its layer as class (e.g. map-layer-area, map-layer-editable)
// and it contains an input/textarea name=geom with the GeoJSON geometry. Popups and markers are
// server rendered `.map-popup-content` / `.map-marker` elements inside it, optionally inside a
// `template.map-content-only`.

const EDITOR_LAYER_NAMES = Object.freeze(['map-layer-editable', 'map-layer-selected', 'map-layer-area']);
const EDITOR_EDIT_LAYER = 'map-layer-editable';

/** Remove consecutive duplicate vertices of a polygon's outer ring. */
function _dedupeRing(ring) {
    return ring.filter((c, i) => i === 0 || c[0] !== ring[i - 1][0] || c[1] !== ring[i - 1][1]);
}

function _geomInput(el) {
    return el.querySelector('textarea[name=geom], input[name=geom]');
}

/**
 * @param {HTMLElement|string|null} container element or id of the geometry container
 * @param {string[]} [layerNames]
 * @returns {{features: object, popups: Object<string, string>, markers: Object<string, string[]>}}
 *   Feature ids are the ids of the geom inputs (unique in the DOM, used to write edits back),
 *   `properties.key` is the item's internal_id, `properties.layer` its layer name.
 *   popups/markers are keyed by feature id.
 */
function editorFeaturesFromDom(container, layerNames = EDITOR_LAYER_NAMES) {
    const root = typeof container === 'string' ? document.getElementById(container) : container;
    const result = { features: { type: 'FeatureCollection', features: [] }, popups: {}, markers: {} };
    if (!root) return result;

    // ordered by layer: later layers are drawn on top
    for (const layer of layerNames) {
        root.querySelectorAll(`.map-draw-element.${layer}`).forEach(el => {
            const input = _geomInput(el);
            if (!input?.value) return;
            let geometry;
            try {
                geometry = JSON.parse(input.value);
            } catch (err) {
                console.error('JSON parsing failed:', input.id, err.message);
                return;
            }
            if (geometry.type !== 'Polygon') return;
            geometry.coordinates = [_dedupeRing(geometry.coordinates[0])];
            result.features.features.push({
                type: 'Feature',
                id: input.id,
                geometry,
                properties: { layer, key: input.dataset.value },
            });
        });
    }

    root.querySelectorAll('.map-draw-element').forEach(el => {
        const input = _geomInput(el);
        if (!input) return;
        // look inside a possible template first, query the map element if no template exists
        const content = el.querySelector('template.map-content-only')?.content || el;
        const popup = content.querySelector('.map-popup-content');
        if (popup) result.popups[input.id] = popup.innerHTML;
        const markers = content.querySelectorAll('.map-marker');
        if (markers.length) result.markers[input.id] = [...markers].map(m => m.innerHTML);
    });
    return result;
}
