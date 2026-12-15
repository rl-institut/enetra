// Area map of the results and comparison views: the areas of one or more scenarios, colored by
// an area metric (choropleth). Requires static/js/map_utils.js, static/js/choropleth.js and
// static/js/base_map.js. The data comes from area_map_data in ports/results.py.
//
// The map listens to `area-map-change` on document, detail: {metric?, scenario?} (scenario id).

// areas which do not exist in the active scenario
const ABSENT_AREA_STYLE = Object.freeze({ color: '#CBD5E1', weight: 1, fillColor: '#F1F5F9', fillOpacity: 0.3, dashArray: '4,4' });

/** Scenario shown first: the first compared (non base) scenario, else the only one. */
function defaultAreaMapScenario(data) {
    return data.scenarios.find(s => !s.is_base) ?? data.scenarios[0];
}

/** Server rendered popup of a feature (<template data-feature-popup>, see c-flaechen-uebersicht). */
function featurePopup(feature) {
    const tpl = document.querySelector(`template[data-feature-popup="${CSS.escape(feature.id)}"]`);
    return tpl ? cloneTemplate(tpl) : null;
}

/**
 * @param {HTMLElement|string} container map element or its id
 * @param {{features: object, scenarios: object[]}} data see area_map_data
 * @param {object} options
 * @param {string} options.cartoApiToken
 * @param {'metric'|'scenario'} [options.colorBy='metric'] hue of the choropleth: per metric
 *   (AREA_METRICS) or the active scenario's color
 * @param {string} [options.legendTemplate='area-map-legend']
 * @returns {BaseMap|null} null if the container does not exist
 */
function showAreaMap(container, data, { cartoApiToken, colorBy = 'metric', legendTemplate = 'area-map-legend' }) {
    const el = typeof container === 'string' ? document.getElementById(container) : container;
    if (!el) return null;
    let active = defaultAreaMapScenario(data) ?? null;
    let metric = DEFAULT_AREA_METRIC;
    let scale = null;

    const isPresent = feature => active?.areas.includes(feature.id) ?? false;
    const value = feature => active?.metrics[metric]?.[feature.id];

    const map = new BaseMap(el, {
        cartoApiToken,
        legendTemplate,
        style: feature => isPresent(feature) ? scale.style(value(feature)) : ABSENT_AREA_STYLE,
        labelOpacity: feature => isPresent(feature) ? 1 : 0.5,
        tooltip: feature => {
            const name = `<b>${escapeHtml(feature.properties.name)}</b>`;
            if (!isPresent(feature)) return `${name}<br>nicht in diesem Szenario`;
            const v = value(feature);
            return `${name}<br>${AREA_METRICS[metric].label}: ${v === undefined ? 'keine Daten' : formatMWh(v) + ' MWh'}`;
        },
        popup: featurePopup,
    });

    function updateScale() {
        // breaks over all scenarios, so colors stay comparable when switching between them
        scale = choropleth({
            // s.metrics[metric] == Object with key of area_id and value of metric value
            values: data.scenarios.flatMap(s => Object.values(s.metrics[metric] ?? {})),
            color: colorBy === 'scenario' ? active?.color ?? '#94A3B8' : AREA_METRICS[metric].color,
            formatValue: formatMWh,
        });
        map.setLegend(scale.legend(`${AREA_METRICS[metric].label} (MWh)`));
    }

    updateScale();
    map.setFeatures(data.features);
    map.listen(document, 'area-map-change', e => {
        if (e.detail.metric) metric = e.detail.metric;
        if (e.detail.scenario) active = data.scenarios.find(s => s.id === e.detail.scenario) ?? null;
        map.select(null);
        updateScale();
        map.restyle();
    });
    return map;
}
