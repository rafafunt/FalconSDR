import assert from 'node:assert/strict';

// Minimal DOM/browser shims so messages.js can be imported directly in Node.
globalThis.localStorage = { getItem: () => null, setItem: () => {} };
globalThis.window = { location: { hash: '' }, addEventListener: () => {} };
globalThis.location = globalThis.window.location;
globalThis.document = {
  documentElement: { dataset: {}, lang: 'en', setAttribute: () => {} },
  createElement: () => ({ style: {}, classList: { add: () => {}, toggle: () => {} }, setAttribute: () => {}, append: () => {} }),
  createTextNode: (s) => ({ textContent: s }),
  addEventListener: () => {},
};
if (!globalThis.navigator) globalThis.navigator = { language: 'en-US' };

const mod = await import('../falconsdr/web/static/js/views/messages.js');
const {
  acarsMeta,
  aprsWeatherParts,
  distFromHome,
  hasCoords,
  isAcarsLink,
  maidenheadToLatLon,
  reassembleAcars,
  tetraMccLabel,
  tetraTimeslot,
  whoOf,
} = mod;

// 1. hasCoords rejects null / undefined / NaN, accepts 0 and valid numeric strings
assert.equal(hasCoords(null), false);
assert.equal(hasCoords({ lat: null, lon: null }), false);
assert.equal(hasCoords({ lat: 52.1, lon: undefined }), false);
assert.equal(hasCoords({ lat: 'NaN', lon: 21.0 }), false);
assert.equal(hasCoords({ lat: 0, lon: 0 }), true);
assert.equal(hasCoords({ lat: 52.23, lon: 21.01 }), true);

// 2. distFromHome rejects null/zero home or null target, computes accurate distance & bearing
const warsaw = { home_lat: 52.2297, home_lon: 21.0122 };
assert.equal(distFromHome(null, null, warsaw), '');
assert.equal(distFromHome(52.0, 21.0, { home_lat: 0, home_lon: 0 }), '');
assert.equal(distFromHome(52.0, 21.0, { home_lat: null, home_lon: 21.0 }), '');
const toGdansk = distFromHome(54.352, 18.6466, warsaw);
assert.match(toGdansk, /^28\d km NW$/);

// 3. Maidenhead 4- and 6-char grid locators + ham callsign extraction via whoOf
const pos6 = maidenheadToLatLon('KO02lf');
assert.ok(pos6 && Math.abs(pos6.lat - 52.2292) < 0.01 && Math.abs(pos6.lon - 20.9583) < 0.01);
const pos4 = maidenheadToLatLon('JO91');
assert.ok(pos4 && pos4.lat === 51.5 && pos4.lon === 19);
assert.equal(maidenheadToLatLon('ZZ99'), null);
assert.equal(whoOf({ kind: 'text', text: 'CQ CQ DE SP9ABC/P KO02lf K' }), 'SP9ABC/P');

// 4. APRS weather formatting (including humidity 0 -> 100%, wind gusts, 24h rain)
const wx = aprsWeatherParts({
  weather: { temp_c: 14.2, humidity: 0, pressure_hpa: 1013.2, wind_mph: 10, gust_mph: 18, wind_dir: 315, rain_24h_hin: 15 },
});
assert.deepEqual(wx, ['14.2 °C', '100%', '1013.2 hPa', '16 (29) km/h NW', '3.8 mm/24h']);

// 5. TETRA MCC country labels & timeslot extraction (never returns Unix epoch ts)
assert.equal(tetraMccLabel(260), 'MCC 260 (PL)');
assert.equal(tetraMccLabel(999), 'MCC 999');
assert.equal(tetraTimeslot({ timeslot: 3, ts: 1767210623.5 }), 3);
assert.equal(tetraTimeslot({ ts: 1767210623.5, summary: 'Call setup · GSSI 100 · TS 2' }), 2);
assert.equal(tetraTimeslot({ ts: 1767210623.5, summary: 'SYNC' }), 1);

// 6. ACARS link-frame filter & multi-block reassembly stripping repeated #CFB sublabel
assert.equal(isAcarsLink({ kind: 'acars', label: '_?', text: '' }), true);
assert.equal(isAcarsLink({ kind: 'acars', label: 'SA', text: '0EV123456' }), true);
assert.equal(isAcarsLink({ kind: 'acars', label: '80', text: 'HELLO' }), false);

const merged = reassembleAcars([
  { id: 1, ts: 1000, kind: 'acars', registration: 'A6-EGM', flight: 'EK01', label: 'H1', msg_no: 'C72A', text: '#CFBPART1\n' },
  { id: 2, ts: 1005, kind: 'acars', registration: 'A6-EGM', flight: 'EK01', label: 'H1', msg_no: 'C72B', text: '#CFBPART2' },
]);
assert.equal(merged.length, 1);
assert.equal(merged[0]._parts, 2);
assert.equal(merged[0].text, '#CFBPART1\nPART2');

// 7. ACARS CSV altitude lookahead and strict route regex (no false routes on words+digits)
const m1 = acarsMeta({ kind: 'acars', label: '16', text: '152148,01234,37012,0005,N 49.255,E 19.676' });
assert.equal(m1.alt, 37012);
assert.equal(m1.fl, 'FL370');
assert.ok(Math.abs(m1.lat - 49.255) < 0.001 && Math.abs(m1.lon - 19.676) < 0.001);
const m2 = acarsMeta({ kind: 'acars', label: '80', text: 'COMMUNICATION123 REGISTRATION456' });
assert.equal(m2.route, '');
const m3 = acarsMeta({ kind: 'acars', label: 'H1', text: '#10BSB0122BA_A6-EGM  OMDBEPWA375' });
assert.equal(m3.route, 'OMDB → EPWA');
