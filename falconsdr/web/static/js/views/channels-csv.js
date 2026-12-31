// Pure RFC 4180 CSV helpers for Memory List import/export (no DOM imports so Node tests can import directly).

const MAX_FREQ_HZ = 10_000_000_000;
const VALID_MODS = new Set(['AM', 'NFM', 'FM', 'WFM', 'SSB', 'DMR', 'YSF', 'TETRA']);
const NUM_OVERRIDES = new Set(['bandwidth_hz', 'trigger_level_dbfs', 'squelch_offset_db', 'linger_time_ms', 'noise_reduction_strength']);
const BOOL_OVERRIDES = new Set(['squelch_enabled', 'noise_reduction_enabled']);

export function csvCell(v) {
  const s = String(v ?? '');
  return /[",\r\n]/.test(s) ? `"${s.replaceAll('"', '""')}"` : s;
}

export function parseCsv(text) {
  const src = String(text || '').replace(/^\uFEFF/, '');
  const rows = [];
  let row = [], cell = '', inQuotes = false;
  for (let i = 0; i < src.length; i++) {
    const ch = src[i];
    if (inQuotes) {
      if (ch === '"' && src[i + 1] === '"') { cell += '"'; i += 1; }
      else if (ch === '"') inQuotes = false;
      else cell += ch;
    } else if (ch === '"' && !cell) {
      inQuotes = true;
    } else if (ch === ',') {
      row.push(cell); cell = '';
    } else if (ch === '\r' || ch === '\n') {
      if (ch === '\r' && src[i + 1] === '\n') i += 1;
      row.push(cell); cell = '';
      if (row.some((c) => c.trim())) rows.push(row);
      row = [];
    } else {
      cell += ch;
    }
  }
  if (cell || row.length) {
    row.push(cell);
    if (row.some((c) => c.trim())) rows.push(row);
  }
  return rows;
}

export function freqSelKey(freqHz) {
  const tag = freqHz % 1000 === 0
    ? String(freqHz / 1000)
    : (freqHz / 1000).toFixed(3).replace(/0+$/, '').replace(/\.$/, '');
  return `freq:${tag}`;
}

export function parseChannelsCsv(text, { toCarrierHz, is833Name, defaultModForHz }) {
  const rows = parseCsv(text).filter((r) => !r[0].trim().startsWith('#'));
  if (!rows.length) return [];
  const head = rows[0].map((c) => c.trim().toLowerCase());
  const hasHeader = head.some((h) => ['freq_hz', 'frequency', 'freq', 'freq_mhz', 'mhz', 'name'].includes(h));
  const data = hasHeader ? rows.slice(1) : rows;
  const col = (...names) => names.map((n) => head.indexOf(n)).find((i) => i >= 0) ?? -1;
  const idxFreq = hasHeader ? col('freq_hz', 'frequency', 'freq_mhz', 'freq', 'mhz') : 0;
  const idxName = hasHeader ? col('name', 'label', 'description', 'comment') : 1;
  const idxMod = hasHeader ? col('modulation', 'mode') : 2;
  const idxEnabled = hasHeader ? col('enabled', 'scan') : 3;
  const idxFolder = hasHeader ? col('folder', 'group', 'bank', 'category') : 4;
  const idxWeight = hasHeader ? col('weight', 'priority') : 5;
  const idxCh833 = hasHeader ? col('ch833') : 6;
  const idxOv = hasHeader ? col('overrides') : 7;
  if (idxFreq < 0) return [];

  const freqHeader = hasHeader ? head[idxFreq] : '';
  const out = [];
  for (const r of data) {
    const rawFreq = parseFloat((r[idxFreq] || '').trim().replace(',', '.'));
    if (!Number.isFinite(rawFreq) || !(rawFreq > 0)) continue;
    const inHz = freqHeader === 'freq_hz' || rawFreq >= 100000;
    const hz = inHz ? Math.round(rawFreq) : toCarrierHz(rawFreq);
    if (!Number.isFinite(hz) || hz <= 0 || hz > MAX_FREQ_HZ) continue;
    const ch833 = idxCh833 >= 0 && r[idxCh833] !== undefined ? r[idxCh833].trim() === '1' : (!inHz && is833Name(rawFreq));
    const rawMod = idxMod >= 0 ? (r[idxMod] || '').trim().toUpperCase() : '';
    const mapped = rawMod === 'FMN' ? 'NFM' : rawMod === 'C4FM' ? 'YSF' : (rawMod === 'USB' || rawMod === 'LSB') ? 'SSB' : rawMod;
    const mod = VALID_MODS.has(mapped) ? mapped : defaultModForHz(hz);
    const enabled = idxEnabled >= 0 && r[idxEnabled] !== undefined ? r[idxEnabled].trim() !== '0' && r[idxEnabled].trim().toLowerCase() !== 'false' : true;
    const weight = idxWeight >= 0 ? Math.max(0, Math.min(20, parseFloat(r[idxWeight]) || 0)) : 0;
    const ch = {
      freq_hz: hz,
      name: idxName >= 0 ? (r[idxName] || '').trim() : '',
      modulation: mod,
      enabled,
      folder: idxFolder >= 0 ? (r[idxFolder] || '').trim() : '',
      weight,
      ch833,
    };
    if (idxOv >= 0 && r[idxOv] && r[idxOv].trim()) {
      try {
        const ov = JSON.parse(r[idxOv]);
        if (ov && typeof ov === 'object' && !Array.isArray(ov)) {
          for (const [k, v] of Object.entries(ov)) {
            if (NUM_OVERRIDES.has(k) && typeof v === 'number' && Number.isFinite(v)) ch[k] = v;
            else if (BOOL_OVERRIDES.has(k) && typeof v === 'boolean') ch[k] = v;
          }
        }
      } catch { /* ignore malformed override JSON */ }
    }
    out.push(ch);
  }
  return out;
}

export function parseBlacklistCsv(text, { toCarrierHz, defaultMarginHz = 5000 }) {
  const rows = parseCsv(text).filter((r) => !r[0].trim().startsWith('#'));
  if (!rows.length) return [];
  const head = rows[0].map((c) => c.trim().toLowerCase());
  const hasHeader = head.some((h) => ['freq_hz', 'frequency', 'freq', 'freq_mhz', 'mhz', 'margin_hz', 'margin_khz', 'margin', 'label'].includes(h));
  const data = hasHeader ? rows.slice(1) : rows;
  const col = (...names) => names.map((n) => head.indexOf(n)).find((i) => i >= 0) ?? -1;
  const idxFreq = hasHeader ? col('freq_hz', 'frequency', 'freq_mhz', 'freq', 'mhz') : 0;
  const idxMargin = hasHeader ? col('margin_hz', 'margin_khz', 'margin', 'bandwidth_hz') : 1;
  const idxLabel = hasHeader ? col('label', 'description', 'name', 'comment') : 2;
  const idxAdded = hasHeader ? col('date_added', 'added', 'date') : 3;
  const idxEnabled = hasHeader ? col('enabled', 'active') : 4;
  const idxFolder = hasHeader ? col('folder', 'group', 'category') : 5;
  if (idxFreq < 0) return [];

  const freqHeader = hasHeader ? head[idxFreq] : '';
  const marginHeader = hasHeader && idxMargin >= 0 ? head[idxMargin] : '';
  const today = new Date().toISOString().slice(0, 10);
  const out = [];
  for (const r of data) {
    const rawFreq = parseFloat((r[idxFreq] || '').trim().replace(',', '.'));
    if (!Number.isFinite(rawFreq) || !(rawFreq > 0)) continue;
    const inHz = freqHeader === 'freq_hz' || rawFreq >= 100000;
    const hz = inHz ? Math.round(rawFreq) : toCarrierHz(rawFreq);
    if (!Number.isFinite(hz) || hz <= 0 || hz > MAX_FREQ_HZ) continue;
    let marginHz = defaultMarginHz;
    if (idxMargin >= 0 && r[idxMargin] !== undefined && r[idxMargin].trim() !== '') {
      const rawM = parseFloat(r[idxMargin].trim().replace(',', '.'));
      if (Number.isFinite(rawM) && rawM >= 0) {
        const isKhz = marginHeader === 'margin_khz' || (marginHeader !== 'margin_hz' && marginHeader !== 'bandwidth_hz' && rawM < 500 && !inHz);
        marginHz = Math.round(Math.min(50_000_000, isKhz ? rawM * 1000 : rawM));
      }
    }
    const enabled = idxEnabled >= 0 && r[idxEnabled] !== undefined && r[idxEnabled].trim() !== ''
      ? r[idxEnabled].trim() !== '0' && r[idxEnabled].trim().toLowerCase() !== 'false'
      : true;
    out.push({
      freq_hz: hz,
      margin_hz: marginHz,
      label: idxLabel >= 0 ? (r[idxLabel] || '').trim() : '',
      date_added: (idxAdded >= 0 && (r[idxAdded] || '').trim()) ? r[idxAdded].trim() : today,
      enabled,
      folder: idxFolder >= 0 ? (r[idxFolder] || '').trim() : '',
    });
  }
  return out;
}
