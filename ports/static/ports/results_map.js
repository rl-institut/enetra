// Requires static/js/map_utils.js, static/js/choropleth.js, static/js/base_map.js

function componentsPopup(components) {
    if (!components || Object.keys(components).length === 0) return null;
    let html = '<div>';
    for (const [category, items] of Object.entries(components)) {
        html += `<b>${escapeHtml(category)}</b><ul>`;
        for (const component of items) {
            html += `<li>${escapeHtml(component.name)}</li>`;
        }
        html += '</ul>';
    }
    return html + '</div>';
}

function formatAreaValue(value) {
    return value === undefined ? 'keine Daten' : formatMWh(value) + ' MWh';
}

/**
 * Map of a single scenario's areas, colored by the selected area metric.
 * Switches the metric on `area-map-change` events ({detail: {metric}}).
 * @param {string} containerId
 * @param {{features: object, metrics: Object<string, Object<string, number>>}} areaMap
 * @param {string} cartoApiToken
 * @returns {BaseMap|null}
 */
function showResultsMap(containerId, areaMap, cartoApiToken) {
    if (!areaMap.features.features.length) return null;  // no areas -> no map
    let metric = 'electricity_generation';
    let scale = null;
    const value = feature => areaMap.metrics[metric]?.[feature.id];

    const map = new BaseMap(containerId, {
        cartoApiToken,
        style: feature => scale.style(value(feature)),
        tooltip: feature => `<b>${escapeHtml(feature.properties.name)}</b><br>${AREA_METRICS[metric].label}: ${formatAreaValue(value(feature))}`,
        popup: feature => componentsPopup(feature.properties.components),
    });

    function updateScale() {
        scale = choropleth({
            values: Object.values(areaMap.metrics[metric] ?? {}),
            color: AREA_METRICS[metric].color,
            formatValue: formatMWh,
        });
        map.setLegend(scale.legend(`${AREA_METRICS[metric].label} (MWh)`));
    }

    updateScale();
    map.setFeatures(areaMap.features);
    map.listen(document, 'area-map-change', e => {
        metric = e.detail.metric;
        updateScale();
        map.restyle();
    });
    return map;
}
