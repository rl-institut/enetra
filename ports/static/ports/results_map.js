// Requires static/js/map_utils.js

function showResultsMap(map_id, carto_api_token, areas) {
    if (!areas || areas.length == 0)
        return;  // no areas -> no map
    const map = L.map(map_id, { zoomControl: true });
    addBaseTiles(map, carto_api_token);

    const layers = L.featureGroup();
    for (let area of areas) {
        const coords = lngLatToLatLng(area.geom.coordinates[0]);
        let poly = L.polygon(coords).addTo(layers);
        if (Object.keys(area.components).length > 0) {
            let desc = '<div>';
            for (let [category, components] of Object.entries(area.components)) {
                desc += '<b>' + category + '</b><ul>';
                for (let component of components) {
                    desc += '<li>' + component.name;
                }
                desc += '</ul>';
            }
            desc += '</div>';
            poly.bindPopup(desc);
        }
        addAreaLabel(map, coords, area.name);
    }
    layers.addTo(map);
    map.fitBounds(layers.getBounds());
}
