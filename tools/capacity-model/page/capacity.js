/* The page decodes capacity-model page-grid results. Only free space changes with the disk controls. */
async function gridFile(name, json = false) {
  const embedded = document.getElementById(name);
  let response;
  if (embedded) {
    const bytes = Uint8Array.from(atob(embedded.textContent), x => x.charCodeAt(0));
    response = new Response(new Blob([bytes]).stream().pipeThrough(new DecompressionStream('gzip')));
  } else {
    response = await fetch(name);
    if (!response.ok) throw new Error(`${name}: HTTP ${response.status}`);
  }
  return json ? response.json() : response.arrayBuffer();
}

const DUR = new Map([[7, '1 week'], [30, '1 month'], [91, '3 months'], [182, '6 months'], [365, '12 months']]);
const ENGINES = {
  pgdump_restic: 'pg_dump + restic (decided)',
  pgbackrest: 'pgBackRest',
  pgdump_partitioned: 'Per-partition pg_dump',
  pgdump_full: 'Full pg_dump daily'
};
const BUNDLES = {
  decided: 'Decided · 50 Hz motion',
  today: 'Today · 5 Hz bursts',
  accel30: 'Continuous 30 Hz accelerometer',
  none: 'No sensor readings'
};
const fmtB = x => {
  const a = Math.abs(x);
  if (a >= 1e12) return (x / 1e12).toFixed(2) + ' TB';
  if (a >= 1e9) return (x / 1e9).toFixed(1) + ' GB';
  if (a >= 1e6) return (x / 1e6).toFixed(1) + ' MB';
  if (a >= 1e3) return (x / 1e3).toFixed(1) + ' kB';
  return x.toFixed(a >= 100 || a === 0 ? 0 : 2) + ' B';
};
const fmtN = x => {
  const a = Math.abs(x);
  if (a >= 1e9) return (x / 1e9).toFixed(2) + ' bn';
  if (a >= 1e6) return (x / 1e6).toFixed(2) + ' M';
  if (a >= 1e4) return (x / 1e3).toFixed(1) + ' k';
  return x.toFixed(a >= 100 ? 0 : 2);
};
const fmtS = s => {
  if (s >= 86400) return (s / 86400).toFixed(1) + ' d';
  if (s >= 3600) return (s / 3600).toFixed(1) + ' h';
  if (s >= 60) return (s / 60).toFixed(1) + ' min';
  return s >= 1 ? s.toFixed(2) + ' s' : (s * 1000).toFixed(1) + ' ms';
};
function fmtU(v, unit) {
  if (!Number.isFinite(v)) return Number.isNaN(v) ? '–' : (v < 0 ? '−∞' : '∞');
  switch (unit) {
    case 'bytes': return fmtB(v);
    case 'bytes_per_day': return fmtB(v) + '/day';
    case 'seconds': return fmtS(v);
    case 'per_second': return fmtN(v) + '/s';
    case 'cores': return v.toFixed(2) + ' cores';
    case 'core_seconds': return fmtN(v) + ' core-s';
    case 'ratio': return v.toFixed(2);
    default: return fmtN(v);
  }
}
const dataValue = (v, u) => `<data value="${v}">${fmtU(v, u)}</data>`;
const utcDate = new Intl.DateTimeFormat('en-US', {timeZone: 'UTC', dateStyle: 'long'});
const fmtCount = x => x >= 1e4 ? fmtN(x) : Math.round(x).toLocaleString('en');
const kind = p => {
  const t = p.join(' ');
  return /assumed:/.test(t) ? 'uses assumptions' : /fit:/.test(t) ? 'fitted' : /measured:/.test(t) ? 'uses measured inputs' : 'computed';
};

const LABEL = {accelerometer: 'Accelerometer', gyroscope: 'Gyroscope', magnetometer: 'Magnetometer', gravity: 'Gravity', linear_acceleration: 'Linear acceleration', rotation_vector: 'Rotation vector', light: 'Light'};
/* today's table and its measured bytes per row on the dedicated server (page data, not a model output) */
const TODAY = {
  android_usage_events: ['App usage events', 'chronicle_usage_events', 980],
  ios_screen_time_captures: ['iOS Screen Time', 'ios_screen_time_usage', 404],
  android_network_usage_buckets: ['App network usage', 'app_network_usage', 360],
  android_notification_events: ['Notifications', 'notification_activity', 475],
  upload_diagnostics: ['Upload diagnostics', 'upload_diagnostics', 506],
  android_settings_snapshots: ['Device settings', 'device_settings', 524],
  android_battery_readings: ['Battery', 'battery_telemetry', 499]
};
const LAY = [
  {id: 'slim', n: 'Row per reading, slim', rc: 'S1',
   what: 'One row per reading: time, an integer stream id, one real column per value (four, and a fifth for the rotation vector); key (stream, time).',
   keeps: 'Plain SQL on single readings.', gives: 'About 24 B of PostgreSQL tuple header and 30 B of index per reading, whatever the codec.'},
  {id: 'arr', n: 'Burst row, float arrays', rc: 'S2a',
   what: 'One row per burst: real[] per axis and an int[] of microsecond offsets, keyed by stream and burst start.',
   keeps: 'Readable in SQL with unnest(); no decoding code.', gives: 'PostgreSQL compresses float arrays poorly (lz4 only; zstd is refused for TOAST).'},
  {id: 'raw', n: 'Burst row, raw packed bytes', rc: 'S3a',
   what: 'One row per burst: float32 planes plus delta-coded offsets in one bytea, stored inline.',
   keeps: 'Fast to write and read; trivial decoder.', gives: 'Not readable in plain SQL; no real compression.'},
  {id: 'zstd', n: 'Burst row, zstd level 19', rc: 'S4d',
   what: 'As raw, then compressed with zstd level 19 by the server before insert.',
   keeps: 'zstd is everywhere.', gives: 'More bytes per reading than pcodec, and slower to encode.'},
  {id: 'pco', n: 'Burst row, pcodec, weekly partitions', rc: 'S5',
   what: 'One row per burst; each axis and the offsets (microseconds) compressed with pcodec; tables split by week received. The proposal’s layout as decided on 9 Dec.',
   keeps: 'Bit-exact; a week drops or backs up as one file.', gives: 'Downloads and preprocessing decode the bytes. A cutoff inside a burst rewrites that row.'},
  {id: 'day', n: 'Day row, pcodec', rc: 'S6b',
   what: 'One row per stream per UTC day, rebuilt each night from the burst rows of the closed day.',
   keeps: 'Smallest measured.', gives: 'Needs the burst table for the open day and a nightly rewrite job; an erasure or cutoff rewrites a whole day.'}
];
const SHOW = [
  ['Disk', ['disk.database', 'disk.pg_wal', 'disk.data_disk_used', 'disk.data_disk_free', 'disk.repack_reserve', 'disk.data_disk_free_after_reserve']],
  ['Backups', ['backup.per_location', 'backup.per_location_after_expire', 'backup.full_copy', 'backup.all_locations', 'backup.disk_free', 'maint.backup_time', 'maint.restore_time']],
  ['Memory', ['ram.pg.typical', 'ram.pg.peak', 'ram.total_worst']],
  ['Ingest', ['tput.peak_readings_s', 'tput.insert_capacity_readings_s', 'tput.headroom', 'cpu.peak_ingest_cores', 'net.upload_per_android_device_day']],
  // the study design has Android and iOS devices with no mix stated: each platform's records and upload bytes apart
  ['Records by platform', ['disk.records.total', 'disk.records.android', 'disk.records.ios', 'net.records_upload_per_android_device_day', 'net.upload_per_ios_device_day']],
  ['Reading the data', ['lat.download_week_stream', 'lat.export_participant', 'lat.export_study', 'lat.dashboard']],
  ['Upkeep', ['maint.vacuum_after_erasure', 'maint.repack_partition', 'maint.repack_guard_data_disk', 'maint.repack_guard_backup', 'maint.storage_move_downtime']]
];
// the tag is evidence from the benchmark runs named in its title, carried by output key: it is the same whatever the
// layout, study or inputs on the page, so its words say where it comes from
function validationTag(v) {
  const within = v.startsWith('validated');
  const outside = v.includes('outside 15%');
  const qualifier = v.includes('replay') ? ' · replay'
    : v.includes('projection') ? ' · projected comparison' : '';
  const label = within ? 'within 15% in benchmark comparisons' : outside ? 'outside 15% in benchmark comparisons'
    : v.startsWith('fit') ? 'fit · ' + v.split(';', 1)[0].replace(/^fit:?\s*/, '') : 'not validated';
  return `<span class="vk ${within ? 'ok' : outside ? 'bad' : 'nv'}" title="${esc(v)}">${esc(label + qualifier)}</span>`;
}


function select(id, values, name, choice) {
  $(id).replaceChildren(...values.map(value => new Option(name(value), value ?? '', false, value === choice)));
}

function readReport(meta, layout, row, dataDisk, backupDisk) {
  const { choices, keys, defaults, free_space: freeSpace } = meta;
  const { values, tables } = layout;
  const floatsEnd = choices.per_layout * keys.length * 12;
  const freeStart = choices.per_layout * keys.length * 14;
  const outputs = tables.orders[tables.row_orders[row]].map(keyIndex => {
    const slot = row * keys.length + keyIndex;
    const key = keys[keyIndex];
    const variant = values.getUint16(floatsEnd + slot * 2, true);
    const [label, prov] = tables.variants[keyIndex][variant];
    const free = freeSpace.findIndex(([k]) => k === key.key);
    const triple = [0, 1, 2].map(i => {
      if (free < 0) return values.getFloat32(slot * 12 + i * 4, true);
      const delta = freeSpace[free][1] === 'data'
        ? choices.data_disk_gb[dataDisk] - defaults.data_disk_gb
        : choices.backup_disk_gb[backupDisk] - defaults.backup_disk_gb;
      return values.getFloat64(freeStart + (row * freeSpace.length + free) * 24 + i * 8, true) + delta * 1e9;
    });
    const [value, lo, hi] = triple;
    return { ...key, value, lo, hi, label, prov };
  });
  const idx = [0, dataDisk, backupDisk, dataDisk * choices.backup_disk_gb.length + backupDisk];
  const checks = tables.checks[row].map(([axis, ids]) => tables.lines[ids[idx[axis]]]);
  return { outputs, checks, byKey: new Map(outputs.map(o => [o.key, o])) };
}

/* measurements */
const SRCNAME = src => src.replace(/_1500_ns-android-us$/, '').replace(/_ns-given$/, '').replace(/^hapt_acc$/, 'HAPT accelerometer').replace(/^hapt_gyro$/, 'HAPT gyroscope')
  .replace(/^wisdm$/, 'WISDM accelerometer').replace(/^tablet-m6_50_plain-/, 'tablet ').replace(/, all 5 values$/, ' (5 values)')
  .replace('linearAcceleration', 'linear acceleration').replace('rotationVector', 'rotation vector');
const span = (rows, f) => { const v = rows.map(r => [f(r), r]).sort((a, b) => a[0] - b[0]); return v.length ? {lo: v[0], hi: v[v.length - 1]} : null; };
/* what was measured for a layout, with the configuration it was measured on */
function measTag(id, { FIN, NSB, rc }) {
  if (id === 'S5') {
    const x = span(FIN.filter(r => !/150 per burst/.test(r.source)), r => r.total);
    return x ? `measured, proposal’s row with ns offsets, about 1,500 per burst: ${x.lo[0].toFixed(2)} (${SRCNAME(x.lo[1].source)}) to ${x.hi[0].toFixed(2)} B/reading (${SRCNAME(x.hi[1].source)})` : '';
  }
  if (id === 'S6b') {
    const x = span(NSB, r => r.s6b_total_ns);
    return x ? `measured, ns offsets, from bursts of about 1,500: ${x.lo[0].toFixed(2)} (${SRCNAME(x.lo[1].source)}) to ${x.hi[0].toFixed(2)} B/reading (${SRCNAME(x.hi[1].source)})` : '';
  }
  const m = rc(id);
  if (!m) return '';
  return id === 'S1' ? `measured on WISDM, microsecond times: ${m.total} B/reading` : `measured on WISDM (about 20 Hz) at 150 per burst, microsecond offsets: ${m.total} B/reading`;
}
function measNote({ FIN, NSB }) {
  const t = span(FIN.filter(r => !/150 per burst/.test(r.source)), r => r.total);
  const d = span(NSB, r => r.s5_payload_ns - r.s5_payload_us);
  const tab = FIN.filter(r => /^tablet/.test(r.source));
  const hap = FIN.filter(r => /^hapt/.test(r.source));
  const k = x => Math.round(x / 1000).toLocaleString('en') + ',000';
  return `Measured (bench/RESULTS.md; PostgreSQL 19.0.1 with pg_tde, encrypted; every load read back bit-exact): each layout on 1.1 M WISDM accelerometer readings (about 20 Hz) at 150 per burst with microsecond offsets, the figure beside each bar says which; ` +
    (t ? `the proposal’s row (S5final: pcodec, monthly partitions, nanosecond offsets) at about 1,500 per burst on the HAPT accelerometer and gyroscope (50 Hz, worn at the waist, ${k(hap[0] ? hap[0].readings : 0)} readings each) and on ${new Set(tab.map(r => r.source.replace(/, all \d+ values$/, ''))).size} motion sensors of an SM-X210 tablet lying still (50 Hz, about ${k(tab[0] ? tab[0].readings : 0)} readings each; the rotation vector with four values and with all five): table totals ${t.lo[0].toFixed(2)} to ${t.hi[0].toFixed(2)} B/reading. ` : '') +
    (d ? `Nanosecond offsets cost ${d.lo[0].toFixed(2)} to ${d.hi[0].toFixed(2)} B/reading more than microseconds in each of those recordings. ` : '') +
    `Computed: the bars and every figure below them. The capacity model applies PostgreSQL 19’s page, tuple, TOAST and index rules to payloads encoded from the same recordings at this study’s rates and burst sizes: accelerometer and gyroscope from HAPT; magnetometer, gravity, linear acceleration and rotation vector (five values) from the tablet; light has no recording, so HAPT accelerometer values stand in. ` +
    `The tablet’s measured tables hold about 120 rows each, so per-table pages are about 1.2 B of their per-reading totals (RESULTS.md, S5final gap 3); a study’s table spreads them over far more readings, so its figure lies below the fixtures’ totals.`;
}
async function startCapacity() {
  const [meta, barBuffer] = await Promise.all([gridFile('grid-meta.json', true), gridFile('grid-bars.bin')]);
  const { choices: c, extra, defaults: d } = meta;
  if (barBuffer.byteLength !== c.layouts.length * c.per_layout * 12) {
    throw new Error('The layout comparison file is incomplete.');
  }
  const bars = new DataView(barBuffer);
  const loaded = new Map();
  const pending = new Map();
  const entries = extra.events;
  const names = c.layouts;
  const rc = id => (extra.results_checks.check || []).find(r => r.layout === id);

  function loadLayout(id) {
    if (!pending.has(id)) {
      pending.set(id, Promise.all([gridFile(`grid-${id}.bin`), gridFile(`grid-${id}-checks.json`, true)])
        .then(([file, tables]) => {
          const stride = meta.keys.length * 14 + meta.free_space.length * 24;
          if (file.byteLength !== c.per_layout * stride || tables.checks.length !== c.per_layout) {
            throw new Error('The selected layout file is incomplete.');
          }
          const layout = { values: new DataView(file), tables };
          loaded.set(id, layout);
          return layout;
        })
        .finally(() => pending.delete(id)));
    }
    return pending.get(id);
  }

  select('#dev', c.android, x => x, d.android);
  select('#ios', c.ios, x => x, d.ios);
  select('#dur', c.collection_days, x => DUR.get(x), d.collection_days);
  select('#screen', c.screen_on_hours, x => x === null ? 'All day' : `Screen on · ${x} h/day`, d.screen_on_hours);
  select('#sensors', c.sensor_sets, x => BUNDLES[x], d.sensor_set);
  select('#beng', c.engines, x => ENGINES[x], d.engine);
  select('#disk', c.data_disk_gb, x => fmtB(x * 1e9), d.data_disk_gb);
  select('#bdisk', c.backup_disk_gb, x => fmtB(x * 1e9), d.backup_disk_gb);
  select('#ki', [1, 2, 3, 4, 5, 6], x => x, 2);
  $('#recordsNote').textContent = `All ${entries.length} record families stay enabled. Each contributes rows from its own platform.`;
  const peaks = extra.phase_backup.map(([, bytes]) => bytes);
  const phases = extra.phase_backup.map(([phase]) => phase);
  $('#phaseNote').textContent = `Partition phase is fixed at day 0 (Sunday 00:00 UTC for weekly partitions). In the default study, phases ${phases.join(', ')} give backup peaks of ${fmtB(Math.min(...peaks))} to ${fmtB(Math.max(...peaks))} per location.`;
  $('#rangeNote').textContent = extra.range;
  $('#capGen').textContent = `Coefficients generated ${extra.coefficients_generated}`;
  $('#capSrv').innerHTML = extra.server_only.map(([k, why]) => `<tr><th scope="row" class="mono">${esc(k)}</th><td class="small">${esc(why)}</td></tr>`).join('');
  $('#bars').innerHTML = LAY.map(l => `<button type="button" class="bar" data-id="${l.id}" aria-pressed="false"><span class="nm">${esc(l.n)}<br><span class="tag"></span></span><span class="tr" aria-hidden="true"><i></i><i></i></span><span class="v"></span></button>`).join('');

  function updateConstraints() {
    const android = +$('#dev').value;
    const ios = +$('#ios').value;
    $('#dev').options[0].disabled = ios === 0;
    $('#ios').options[0].disabled = android === 0;
    const spans = c.spans.filter(span => span > +$('#dur').value);
    $('#enr').options[1].disabled = spans.length === 0;
    if (spans.length === 0) $('#enr').value = 'together';
    const span = $('#span');
    if (span.options.length !== spans.length) {
      const selected = +span.value;
      select('#span', spans, x => DUR.get(x), spans.includes(selected) ? selected : spans[0]);
    }
    $('#spanField').hidden = $('#enr').value === 'together';
  }

  function settings() {
    const android = +$('#dev').value;
    const ios = +$('#ios').value;
    const days = +$('#dur').value;
    const span = $('#enr').value === 'rolling' ? +$('#span').value : null;
    const device = c.devices.findIndex(([a, i]) => a === android && i === ios);
    const calendar = c.calendar.findIndex(([length, end]) => length === days && end === span);
    const screen = $('#screen').selectedIndex;
    const sensor = $('#sensors').selectedIndex;
    const engine = $('#beng').selectedIndex;
    const row = (((device * c.calendar.length + calendar) * c.screen_on_hours.length + screen) * c.sensor_sets.length + sensor) * c.engines.length + engine;
    const reference = android === d.android && ios === d.ios && days === d.collection_days && span === null
      && c.screen_on_hours[screen] === d.screen_on_hours && c.sensor_sets[sensor] === d.sensor_set && c.engines[engine] === d.engine;
    return { android, ios, days, sensor, row, reference, engine: c.engines[engine], dataDisk: $('#disk').selectedIndex, backupDisk: $('#bdisk').selectedIndex };
  }

  function paintBars(row, selected) {
    const stats = names.map((id, i) => {
      const offset = (i * c.per_layout + row) * 12;
      const vals = [0, 4, 8].map(o => bars.getFloat32(offset + o, true));
      return [id, ...vals];
    });
    const max = Math.max(1, ...stats.map(([, s, e]) => s + e));
    for (const [id, sensor, records, readings] of stats) {
      const button = $('#bars [data-id="' + id + '"]');
      button.classList.toggle('sel', id === selected);
      button.setAttribute('aria-pressed', id === selected);
      button.querySelector('.tag').textContent = readings > 0 ? `${(sensor / readings).toFixed(2)} B/reading for this study` : 'No sensor readings';
      const [sensorBar, recordBar] = button.querySelectorAll('i');
      sensorBar.style.width = `${sensor / max * 100}%`;
      recordBar.style.width = `${records / max * 100}%`;
      button.querySelector('.v').textContent = fmtB(sensor + records);
    }
  }

  function paintDetails(r, s) {
    const v = k => r.byKey.get(k)?.value ?? 0;
    if ($('#sensorDetails').open) {
      $('#sensT tbody').innerHTML = c.sensor_set_sensors[s.sensor].map(sens => {
        const enabled = sens.on && s.android > 0;
        const schedule = sens.mode === 'schedule';
        const rate = enabled ? fmtCount(v('sensor.' + sens.name + '.readings_per_device_day')) : '–';
        return `<tr><th scope="row">${esc(LABEL[sens.name] || sens.name)}</th>` +
          (enabled && !schedule ? '<td class="r" colspan="3">On change</td>' :
            [sens.hz, sens.burst_s, sens.every_s].map(x => `<td class="r">${enabled ? x : '–'}</td>`).join('')) +
          `<td class="r num">${rate}</td></tr>`;
      }).join('');
    }
    if ($('#eventDetails').open) {
      $('#evT tbody').innerHTML = entries.map(e => {
        const [name, table, today] = TODAY[e.layout] || [e.name, e.layout, '–'];
        const rows = v('rows.records.' + e.layout);
        return `<tr><th scope="row">${esc(name)}<br><span class="tag mono">${esc(table)}</span></th>
          <td class="r num">${e.rows_per_device_day.toFixed(1)}</td><td class="r num">${today}</td>
          <td class="r num">${rows > 0 ? (v('disk.records.' + e.layout) / rows).toFixed(0) : '–'}</td></tr>`;
      }).join('');
    }
    if ($('#allOutputs').open) {
      $('#capAll').innerHTML = r.outputs.map(o => `<tr data-key="${esc(o.key)}" data-section="${esc(o.section)}" data-unit="${o.unit}">
        <td><span class="mono">${esc(o.key)}</span><br><span class="output-label">${esc(o.label)}</span></td>
        <td class="r num">${dataValue(o.value, o.unit)}<br><span class="tag">${dataValue(o.lo, o.unit)} to ${dataValue(o.hi, o.unit)}</span></td>
        <td class="small"><ul>${o.prov.map(p => `<li>${esc(p)}</li>`).join('')}</ul><span class="tag">${esc(o.validation)}</span></td></tr>`).join('');
    }
  }

  function paintReport(r, s, layout) {
    const v = k => r.byKey.get(k)?.value ?? 0;
    const reading = v('readings_total');
    const bursts = v('bursts_per_device_day');
    $('#kR').textContent = fmtCount(reading);
    $('#kD').textContent = reading > 0 ? fmtCount(v('readings_per_device_day')) : '–';
    $('#kB').textContent = reading > 0 && bursts ? fmtCount(v('readings_per_device_day') / bursts) : '–';
    const sensor = v('disk.sensor.total');
    const devices = [s.android ? `${s.android} Android` : '', s.ios ? `${s.ios} iOS` : ''].filter(Boolean).join(' + ');
    $('#selName').textContent = `${fmtB(sensor + v('disk.records.total'))} for ${devices} · ${DUR.get(s.days)} per device`;
    $('#selNote').textContent = layout.what;
    const breakdown = [[reading > 0 ? 'Sensor readings' : 'Sensor table (schema overhead)', reading, sensor]]
      .concat(entries.map(e => [(TODAY[e.layout] || [e.name])[0], v('rows.records.' + e.layout), v('disk.records.' + e.layout)]))
      .concat([['Uploads, stream days, lookups, catalog', null, v('disk.uploads') + v('disk.small')]]);
    $('#brk tbody').innerHTML = breakdown.map(([label, rows, bytes]) => `<tr><th scope="row">${esc(label)}</th><td class="r num">${rows === null ? '' : fmtCount(rows)}</td><td class="r num">${fmtB(bytes)}</td></tr>`).join('');
    $('#capT').textContent = 'Server for this study';
    const levelLabels = { ok: 'OK', warn: 'Warning', fail: 'Fails' };
    $('#capChecks').innerHTML = r.checks.map(([level, line]) => `<li class="${level}"><b>${levelLabels[level]}</b> <span>${esc(line)}</span></li>`).join('');
    $('#capOut').innerHTML = SHOW.map(([heading, keys]) => {
      const outputs = keys.map(k => r.byKey.get(k)).filter(Boolean);
      if (outputs.length === 0) return '';
      const rows = outputs.map(o => {
        const range = Math.abs(o.hi - o.lo) > 1e-12 * Math.max(1, Math.abs(o.value))
          ? `<br><span class="tag">${fmtU(o.lo, o.unit)} to ${fmtU(o.hi, o.unit)}</span>` : '';
        return `<tr data-key="${esc(o.key)}"><td>${esc(o.label)}<br><span class="tag">${kind(o.prov)}</span> ${validationTag(o.validation)}</td>
          <td class="r num"><b>${dataValue(o.value, o.unit)}</b>${range}</td></tr>`;
      }).join('');
      if (heading !== 'Backups' || s.engine !== 'pgdump_restic') {
        return `<tr><th colspan="2" class="sec">${esc(heading)}</th></tr>` + rows;
      }
      const { start, dates, worst_start: worstStart, worst_peak_bytes: worstPeak,
        no_erasures_peak_bytes: noErasuresPeak, erasures_per_month: erasures } = extra.backup_calendar;
      const calendar = utcDate.format(new Date(start));
      const worstCalendar = utcDate.format(new Date(worstStart));
      const gb = bytes => (bytes / 1e9).toLocaleString('en-US', {minimumFractionDigits: 1, maximumFractionDigits: 1}) + ' GB';
      const reference = s.reference && layout.id === d.layout
        ? `<p id="backupStartSweep">Across ${dates} daily starts for this reference study, the highest estimated peak before retention is ${gb(worstPeak)} per location (${worstCalendar} start). With zero erasures, it rises to ${gb(noErasuresPeak)} per location before prune workspace.</p>`
        : '';
      return `<tr><th colspan="2" class="sec">${esc(heading)}</th></tr>` + rows +
        `<tr id="resticSpaceNote"><td colspan="2" class="small mute">
          <p>Calendar start ${calendar}, 00:00 UTC. The peak before retention includes the new nightly set and previously kept sets. Open-partition dumps are charged separately. The model assumes ${erasures} participant ${erasures === 1 ? 'erasure' : 'erasures'} per month.</p>
          ${reference}
          <p>Post-retention space counts the data referenced by kept sets. Restic prune may need additional workspace.</p>
          <p>The estimate covers collection through the first nightly backup at or after it ends and assumes evenly spread arrivals. An active server continues backing up, and the last week can close later.</p>
        </td></tr>`;
    }).join('');
    paintDetails(r, s);
  }

  let selected = d.layout;
  let version = 0;
  let current;
  async function update() {
    const request = ++version;
    const id = selected;
    const s = settings();
    paintBars(s.row, id);
    let layout = loaded.get(id);
    if (!layout) {
      $('#loadState').textContent = 'Loading the selected layout…';
      $('#selectedMetrics').setAttribute('aria-hidden', 'true');
      $('#cap').hidden = true;
      $('#selPanel').hidden = true;
      current = undefined;
    }
    try {
      if (!layout) layout = await loadLayout(id);
      if (request !== version) return;
      const r = readReport(meta, layout, s.row, s.dataDisk, s.backupDisk);
      paintReport(r, s, LAY.find(l => l.id === id));
      current = [r, s];
    } catch (error) {
      if (request !== version) return;
      loaded.delete(id);
      current = undefined;
      $('#selectedMetrics').setAttribute('aria-hidden', 'true');
      $('#cap').hidden = true;
      $('#selPanel').hidden = true;
      $('#loadState').textContent = `Could not load this layout. Select it to retry. ${error.message}`;
      return;
    }
    $('#selectedMetrics').removeAttribute('aria-hidden');
    $('#cap').hidden = false;
    $('#selPanel').hidden = false;
    $('#loadState').textContent = '';
  }

  for (const control of ['#dev', '#ios', '#dur', '#enr', '#span', '#screen', '#sensors', '#beng', '#disk', '#bdisk']) {
    $(control).addEventListener('change', () => {
      updateConstraints();
      update();
    });
  }
  $('#bars').addEventListener('click', e => {
    const button = e.target.closest('button');
    if (button) {
      selected = button.dataset.id;
      update();
    }
  });
  for (const detail of ['#sensorDetails', '#eventDetails', '#allOutputs']) {
    $(detail).addEventListener('toggle', () => {
      if (current && $(detail).open) paintDetails(...current);
    });
  }

  const { results_checks: measured, key_cost: keyCost } = extra;
  const FIN = measured.s5final || [];
  const NSB = (measured.nsburst || []).filter(r => r.median_burst >= 1400 && (/android-us$/.test(r.source) || /m6_50_plain/.test(r.source)));
  const measuredRows = { FIN, NSB, rc };
  $('#measNote').textContent = measNote(measuredRows);
  $('#optCards').innerHTML = LAY.map(l => {
    const [a, b] = extra.layout_cards[names.indexOf(l.id)];
    return `<div class="panel opt"><h3><span>${esc(l.n)}</span><span class="num">${b.toFixed(2)} B</span></h3>
      <span class="tag">Computed, one accelerometer (HAPT) at 50 Hz × 30 s: ${b.toFixed(2)} B/reading. At 5 Hz × 30 s: ${a.toFixed(2)} B/reading. ${esc(measTag(l.rc, measuredRows))}</span>
      <dl><dt>Stores</dt><dd>${esc(l.what)}</dd><dt>Keeps</dt><dd>${esc(l.keeps)}</dd><dt>Gives up</dt><dd>${esc(l.gives)}</dd></dl></div>`;
  }).join('');

  function paintKeys() {
    const selectedType = $('#kt').value;
    const sharing = +$('#ks').value;
    const indexes = +$('#ki').value;
    const cost = (kind, share) => keyCost.cost[keyCost.kinds.indexOf(kind)][keyCost.shares.indexOf(share)][indexes - 1];
    const format = n => n.toFixed(n < 1 ? 2 : 1) + ' B';
    $('#kc').textContent = format(cost(selectedType, sharing)) + ' per reading';
    $('#kx').textContent = sharing === 1 ? 'Every reading pays for its own key.' : `One key is shared by ${sharing} readings.`;
    const opts = [['integer per reading', '4', 1], ['bigint per reading', '8', 1], ['UUID v4 per reading', '16v4', 1], ['UUID as text per reading', '37', 1], ['bigint per burst of 150', '8', 150], ['UUID v7 per burst of 150', '16v7', 150]];
    const rows = opts.map(([label, kind, share]) => [label, cost(kind, share)]);
    const max = Math.max(...rows.map(([, n]) => n));
    $('#kbars').innerHTML = rows.map(([label, n]) => `<div class="bar" style="cursor:default"><span class="nm">${esc(label)}</span><div class="tr"><i style="width:${n / max * 100}%;background:var(--sens)"></i></div><span class="v">${format(n)}</span></div>`).join('');
  }
  for (const control of ['#kt', '#ks', '#ki']) $(control).addEventListener('change', paintKeys);
  paintKeys();
  updateConstraints();
  await update();
}

startCapacity().catch(error => {
  $('#loadState').textContent = `Study results unavailable. ${error.message}`;
  console.error(error);
});
