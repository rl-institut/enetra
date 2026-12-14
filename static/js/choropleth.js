// Sequential choropleth color scales for the read-only maps. Requires leaflet-independent code only.

const CHOROPLETH_NO_DATA_STYLE = Object.freeze({
    color: '#CBD5E1', weight: 1, fillColor: '#E2E8F0', fillOpacity: 0.6, dashArray: null,
});

function _hexToRgb(hex) {
    const h = hex.replace('#', '');
    const full = h.length === 3 ? [...h].map(c => c + c).join('') : h;
    return [0, 2, 4].map(i => parseInt(full.slice(i, i + 2), 16));
}

function _rgbToHex(rgb) {
    return '#' + rgb.map(c => Math.round(c).toString(16).padStart(2, '0')).join('');
}

/**
 * Linear mix of two hex colors.
 * @param {string} a
 * @param {string} b
 * @param {number} t 0 → a, 1 → b
 * @returns {string}
 */
function mixHex(a, b, t) {
    const ca = _hexToRgb(a);
    const cb = _hexToRgb(b);
    return _rgbToHex(ca.map((c, i) => c + (cb[i] - c) * t));
}

/**
 * n shades of a base color, from light (mixed with white) over the base color to dark.
 * @param {string} base hex color
 * @param {number} n
 * @returns {string[]}
 */
function sequentialColors(base, n) {
    if (n === 1) return [base];
    return Array.from({ length: n }, (_, i) => {
        const t = i / (n - 1);
        return t <= 0.5
            ? mixHex('#ffffff', base, 0.25 + 1.5 * t)
            : mixHex(base, '#000000', (t - 0.5) * 0.5);
    });
}

/**
 * Class breaks for the positive values.
 * @param {number[]} values positive, finite
 * @param {number} classes
 * @param {'equal'|'quantile'} method
 * @returns {number[]} upper bounds of each class, ascending; last == max
 */
function _breaks(values, classes, method) {
    const sorted = [...values].sort((a, b) => a - b);
    const min = sorted[0];
    const max = sorted[sorted.length - 1];
    if (min === max) return [max];
    const n = Math.min(classes, sorted.length);
    const breaks = [];
    for (let i = 1; i <= n; i++) {
        breaks.push(method === 'quantile'
            ? sorted[Math.ceil(i * sorted.length / n) - 1]
            : min + (max - min) * i / n);
    }
    // quantiles can repeat for duplicate values
    return [...new Set(breaks)];
}

/**
 * Sequential choropleth scale.
 *
 * Values <= 0 or missing count as "no data" (e.g. areas without generation).
 *
 * @param {object} options
 * @param {number[]} options.values all values the scale should cover (e.g. over all scenarios,
 *   so colors stay comparable when switching between them)
 * @param {string} options.color hex base color
 * @param {number} [options.classes=5]
 * @param {'equal'|'quantile'} [options.method='equal']
 * @param {(v: number) => string} [options.formatValue] used for legend labels
 * @param {string} [options.noDataLabel]
 */
function choropleth({ values, color, classes = 5, method = 'equal', formatValue = v => String(v), noDataLabel = '0 / keine Daten' }) {
    const positive = values.filter(v => Number.isFinite(v) && v > 0);
    const breaks = positive.length ? _breaks(positive, classes, method) : [];
    const colors = sequentialColors(color, Math.max(breaks.length, 1));
    const min = positive.length ? Math.min(...positive) : 0;

    function colorFor(value) {
        if (!Number.isFinite(value) || value <= 0 || !breaks.length) return null;
        const index = breaks.findIndex(upper => value <= upper);
        return colors[index === -1 ? colors.length - 1 : index];
    }

    return {
        breaks,
        colors,
        colorFor,
        /** Leaflet path style for a value */
        style(value) {
            const fill = colorFor(value);
            if (!fill) return { ...CHOROPLETH_NO_DATA_STYLE };
            return { color: mixHex(fill, '#000000', 0.25), weight: 1.5, fillColor: fill, fillOpacity: 0.85, dashArray: null };
        },
        /** Legend for BaseMap.setLegend */
        legend(title) {
            const items = breaks.map((upper, i) => ({
                color: colors[i],
                label: `${formatValue(i === 0 ? min : breaks[i - 1])} – ${formatValue(upper)}`,
            }));
            items.push({ color: CHOROPLETH_NO_DATA_STYLE.fillColor, label: noDataLabel });
            return { title, items };
        },
    };
}
