import assert from 'node:assert/strict';
import { csvCell, freqSelKey, parseBlacklistCsv, parseChannelsCsv, parseCsv } from '../falconsdr/web/static/js/views/channels-csv.js';

const toCarrierHz = (mhz) => Math.round(mhz * 1e6);
const is833Name = (mhz) => {
  const hz = Math.round(mhz * 1e6);
  return hz >= 118e6 && hz <= 137e6 && hz % 25000 === 5000;
};
const defaultModForHz = (hz) => (hz < 30e6 || (hz >= 108e6 && hz <= 137e6) ? 'AM' : 'NFM');
const opts = { toCarrierHz, is833Name, defaultModForHz };

// 1. freqSelKey preserves exact fractional kHz matching falconsdr/playback/organizer.py format_freq_tag
assert.equal(freqSelKey(130_875_000), 'freq:130875');
assert.equal(freqSelKey(446_006_250), 'freq:446006.25');
assert.equal(freqSelKey(148_512_500), 'freq:148512.5');
assert.equal(freqSelKey(126_808_333), 'freq:126808.333');

// 2. parseCsv handles BOM, CRLF, quoted commas/quotes, and unquoted quotes mid-cell
const rows = parseCsv('\uFEFFa,b,c\r\n1,"two, ""2""",Repeater 2" whip\r\n3,four,five');
assert.equal(rows.length, 3);
assert.deepEqual(rows[1], ['1', 'two, "2"', 'Repeater 2" whip']);
assert.deepEqual(rows[2], ['3', 'four', 'five']);
assert.equal(csvCell('a, "b"'), '"a, ""b"""');
assert.equal(csvCell('plain'), 'plain');

// 3. FalconSDR export format with valid & invalid overrides (bad types dropped, never crash PUT /api/channels)
const falconCsv = [
  'freq_hz,name,modulation,enabled,folder,weight,ch833,overrides',
  '130875000,Warszawa Radar,AM,1,Airband,2.5,0,"{""trigger_level_dbfs"":-55,""squelch_enabled"":false,""bandwidth_hz"":""wide""}"',
  '446006250,"PMR, Ch 1",NFM,0,Local,0,0,not-json',
].join('\n');
const parsedFalcon = parseChannelsCsv(falconCsv, opts);
assert.equal(parsedFalcon.length, 2);
assert.equal(parsedFalcon[0].freq_hz, 130_875_000);
assert.equal(parsedFalcon[0].trigger_level_dbfs, -55);
assert.equal(parsedFalcon[0].squelch_enabled, false);
assert.equal(parsedFalcon[0].bandwidth_hz, undefined);
assert.equal(parsedFalcon[1].name, 'PMR, Ch 1');
assert.equal(parsedFalcon[1].enabled, false);

// 4. Non-col-0 freq_hz header does not import row IDs as MHz frequencies
const nonCol0 = 'id,freq_hz,name,mode\n1,145500000,Calling,FMN\n2,7074000,40m USB,USB\n3,3700000,80m LSB,LSB\n4,439000000,Fusion,C4FM';
const parsedChirp = parseChannelsCsv(nonCol0, opts);
assert.equal(parsedChirp.length, 4);
assert.equal(parsedChirp[0].freq_hz, 145_500_000);
assert.equal(parsedChirp[0].modulation, 'NFM');
assert.equal(parsedChirp[1].modulation, 'SSB');
assert.equal(parsedChirp[2].modulation, 'SSB');
assert.equal(parsedChirp[3].modulation, 'YSF');

// 5. Invalid, zero-rounding, Infinity, and out-of-range frequencies are rejected
const badFreqs = [
  'Frequency,Name,Mode',
  '0,Zero,AM',
  '-145.5,Negative,NFM',
  '0.0000001,TinyRoundingToZero,AM',
  'Infinity,Inf,AM',
  '99999999999,TooHigh,NFM',
  '126.805,Valid833,AM',
].join('\n');
const parsedValid = parseChannelsCsv(badFreqs, opts);
assert.equal(parsedValid.length, 1);
assert.equal(parsedValid[0].name, 'Valid833');
assert.equal(parsedValid[0].ch833, true);

// 6. parseBlacklistCsv handles FalconSDR export, MHz + kHz margins, disabled entries, folders, and invalid rows
const blCsv = [
  'freq_hz,margin_hz,label,date_added,enabled,folder',
  '121500000,7500,"Local spur, PC",2026-10-01,1,Interference',
  '145500000,5000,Disabled test,2026-10-02,0,Tests',
].join('\n');
const parsedBl = parseBlacklistCsv(blCsv, { toCarrierHz, defaultMarginHz: 5000 });
assert.equal(parsedBl.length, 2);
assert.equal(parsedBl[0].freq_hz, 121_500_000);
assert.equal(parsedBl[0].margin_hz, 7500);
assert.equal(parsedBl[0].label, 'Local spur, PC');
assert.equal(parsedBl[0].enabled, true);
assert.equal(parsedBl[0].folder, 'Interference');
assert.equal(parsedBl[1].enabled, false);
assert.equal(parsedBl[1].folder, 'Tests');

const blMhzCsv = [
  '# comment',
  'frequency,margin_khz,description,folder',
  '128.000,12.5,Router noise,Home',
  '0,5,Invalid zero,Home',
  '131.525,,Default margin,Air',
].join('\n');
const parsedBlMhz = parseBlacklistCsv(blMhzCsv, { toCarrierHz, defaultMarginHz: 5000 });
assert.equal(parsedBlMhz.length, 2);
assert.equal(parsedBlMhz[0].freq_hz, 128_000_000);
assert.equal(parsedBlMhz[0].margin_hz, 12_500);
assert.equal(parsedBlMhz[0].folder, 'Home');
assert.equal(parsedBlMhz[1].freq_hz, 131_525_000);
assert.equal(parsedBlMhz[1].margin_hz, 5000);

console.log('test_channels_csv.mjs: all assertions passed');
