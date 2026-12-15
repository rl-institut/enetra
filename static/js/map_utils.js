// Shared helpers for the read-only Leaflet maps (results, scenario comparison).
// Requires leaflet.js to be loaded first.

const CARTO_TILE_URL = 'https://{s}.basemaps.cartocdn.com/light_all/{z}/{x}/{y}{r}.png';
const CARTO_ATTRIBUTION = '© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors © <a href="https://carto.com/attributions">CARTO</a>';

/**
 * Add the CARTO light basemap to a map.
 * @param {L.Map} map
 * @param {string} [cartoApiToken] appended as ?key=, omitted when empty
 * @param {object} [options] extra L.tileLayer options (override the defaults)
 * @returns {L.TileLayer}
 */
function addBaseTiles(map, cartoApiToken, options = {}) {
    const url = cartoApiToken ? CARTO_TILE_URL + '?key=' + cartoApiToken : CARTO_TILE_URL;
    return L.tileLayer(url, {
        attribution: CARTO_ATTRIBUTION,
        subdomains: 'abcd',
        maxZoom: 20,
        ...options,
    }).addTo(map);
}

/**
 * Convert a GeoJSON polygon ring ([lng, lat]) to Leaflet order ([lat, lng]).
 * @param {number[][]} ring
 * @returns {number[][]}
 */
function lngLatToLatLng(ring) {
    return ring.map(([lng, lat]) => [lat, lng]);
}

/**
 * Area-weighted center of a polygon, the same as Leaflet's polygon.getCenter(), but without
 * needing a map view (EPSG:3857, Leaflet's default CRS).
 * @param {number[][]} coords [lat, lng] pairs of the outer ring
 * @returns {number[]} [lat, lng]
 */
function centroid(coords) {
    const center = L.PolyUtil.polygonCenter(coords, L.CRS.EPSG3857);
    return [center.lat, center.lng];
}

/**
 * Escape text for use in HTML strings (popups, tooltips, div icons).
 * @param {string} text
 * @returns {string}
 */
function escapeHtml(text) {
    const div = document.createElement('div');
    div.textContent = text;
    return div.innerHTML;
}

/**
 * Text label icon centered on its anchor, white outline for readability.
 * @param {string} name plain text, gets escaped
 * @param {number} [opacity=1]
 * @returns {L.DivIcon}
 */
function makeLabelIcon(name, opacity = 1) {
    const shadow = '-1px -1px 0 #fff,1px -1px 0 #fff,-1px 1px 0 #fff,1px 1px 0 #fff';
    return L.divIcon({
        html: `<span style="display:inline-block;font-family:'Inter',sans-serif;font-weight:500;font-size:14px;color:#000;text-shadow:${shadow};white-space:nowrap;transform:translate(-50%,-50%);opacity:${opacity}">${escapeHtml(name)}</span>`,
        className: 'map-label-icon',
        iconSize: [0, 0],
        iconAnchor: [0, 0],
    });
}

/**
 * Add a non-interactive text label at the centroid of a polygon.
 * @param {L.Map|L.LayerGroup} target
 * @param {number[][]} coords [lat, lng] pairs
 * @param {string} name
 * @param {number} [opacity=1]
 * @returns {L.Marker}
 */
function addAreaLabel(target, coords, name, opacity = 1) {
    return L.marker(centroid(coords), {
        icon: makeLabelIcon(name, opacity),
        interactive: false,
        zIndexOffset: 500,
    }).addTo(target);
}

/**
 * Change the opacity of a label created with addAreaLabel.
 * @param {L.Marker} label
 * @param {number} opacity
 */
function setLabelOpacity(label, opacity) {
    const span = label.getElement()?.querySelector('span');
    if (span) span.style.opacity = opacity;
}

/**
 * Area metrics shown on the maps. Keys match AREA_METRIC_CARRIERS in ports/results.py,
 * values are in kWh.
 */
const AREA_METRICS = Object.freeze({
    electricity_generation: { label: 'Stromerzeugung', color: '#0891B2' },
    heat_generation: { label: 'Wärmeerzeugung', color: '#EA580C' },
});
// metric shown initially by the map, its dropdown and side panels
const DEFAULT_AREA_METRIC = Object.keys(AREA_METRICS)[0];

/**
 * Format an energy value given in kWh as MWh (German number format).
 * @param {number} kwh
 * @returns {string}
 */
function formatMWh(kwh) {
    return (kwh / 1000).toLocaleString('de-DE', { maximumFractionDigits: 1 });
}

/**
 * Clone the first element of a <template>.
 * @param {HTMLTemplateElement|string} template element or id
 * @returns {HTMLElement|null}
 */
function cloneTemplate(template) {
    const tpl = typeof template === 'string' ? document.getElementById(template) : template;
    return tpl?.content.firstElementChild?.cloneNode(true) ?? null;
}

/**
 * Set the text of all [data-field=<key>] elements inside root (textContent, so no escaping needed).
 * @param {Element} root
 * @param {Object<string, string>} fields
 */
function setFields(root, fields) {
    for (const [key, text] of Object.entries(fields)) {
        root.querySelectorAll(`[data-field="${key}"]`).forEach(el => { el.textContent = text; });
    }
}
