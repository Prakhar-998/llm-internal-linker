/**
 * LinkerStatus.gs  (new file next to Code.gs)
 *
 * Shows the internal linker's result for every drafted article in an "Internal Linking" column,
 * so the team can see which articles have been linked, are waiting, or need a look.
 *
 * Reads:  the linker's control sheet (Processed + Link Checks tabs). The linker itself never
 *         writes to the MasterSheet; this script copies its results across.
 * Writes: ONLY the "Internal Linking" column (and its header cell once, if that cell is empty).
 *         Nothing else in the MasterSheet is touched.
 *
 * It also restarts the linker when articles are left waiting: GitHub's own 30-minute schedule is
 * best-effort and often skips runs, so every refresh that finds rows waiting (or due a retry) sends
 * one "run now" signal to GitHub, at most every KICK_EVERY_MINUTES. The result is kept in the
 * script property LINKER_LAST_KICK (e.g. "2026-11-18 14:50 sent 3 waiting" or "... failed 401").
 *
 * Setup (once):
 *   1. Project Settings -> Script properties -> add
 *        LINKER_CONTROL_SHEET_ID = <your control sheet ID>
 *   2. Run syncLinkerStatusNow once from the editor (approve access to the control sheet).
 *   3. Acme -> Admin -> Turn on internal-link status (every 15 min).
 */

const LINKER_STATUS = {
  HEADER: 'Internal Linking',
  EVERY_MINUTES: 15,          // 1, 5, 10, 15 or 30
  KICK_EVERY_MINUTES: 25,     // at most one "run now" signal to GitHub this often while rows wait
  PROCESSED_TAB: 'Processed',
  CHECKS_TAB: 'Link Checks',
  MAX_ERRORS: 5               // same as run.max_errors_per_post in the linker's settings.yaml
};

/* ---------- Scheduling and menu entry points ---------- */

function turnOnLinkerStatusSync() {
  turnOffLinkerStatusSync(true);
  ScriptApp.newTrigger('syncLinkerStatusAuto').timeBased().everyMinutes(LINKER_STATUS.EVERY_MINUTES).create();
  SpreadsheetApp.getActive().toast('On. The Internal Linking column refreshes every ' + LINKER_STATUS.EVERY_MINUTES + ' minutes.', 'Acme', 8);
}

function turnOffLinkerStatusSync(quiet) {
  ScriptApp.getProjectTriggers().forEach(function (t) {
    if (t.getHandlerFunction() === 'syncLinkerStatusAuto') ScriptApp.deleteTrigger(t);
  });
  if (quiet !== true) SpreadsheetApp.getActive().toast('Internal-link status refresh is off.', 'Acme', 6);
}

function syncLinkerStatusAuto() { runLinkerStatus_(false); }
function syncLinkerStatusNow() { runLinkerStatus_(true); }

/* ---------- The sync ---------- */

function runLinkerStatus_(manual) {
  const ss = SpreadsheetApp.getActive();
  const id = (PropertiesService.getScriptProperties().getProperty('LINKER_CONTROL_SHEET_ID') || '').trim();
  if (!id) {
    if (manual) SpreadsheetApp.getUi().alert('Add the script property LINKER_CONTROL_SHEET_ID first (Project Settings -> Script properties).');
    return;
  }
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(manual ? 10000 : 60000)) {
    if (manual) ss.toast('Another run is in progress. Try again in a minute.', 'Acme', 6);
    return;
  }
  let updated = 0, waiting = 0;
  try {
    const results = readLinkerResults_(id);
    ss.getSheets().forEach(function (sheet) {
      const r = writeStatusColumn_(sheet, results);
      updated += r.changed; waiting += r.waiting;
    });
  } catch (e) {
    if (manual) SpreadsheetApp.getUi().alert('Could not refresh the internal-link status: ' + e.message);
    else console.warn('Linker status: ' + e.message);
    return;
  } finally {
    lock.releaseLock();
  }
  const kicked = waiting ? kickLinkerIfDue_(waiting, manual) : '';
  if (manual) ss.toast((updated ? updated + ' status cell(s) updated.' : 'Internal-link status is up to date.') +
                       (kicked ? ' ' + kicked : ''), 'Acme', 8);
}

// Sends one "run now" signal to GitHub if rows are waiting and the last signal was a while ago.
// No post IDs are sent, so the run treats them like a scheduled run (incl. the 10-minute
// "someone may still be editing" wait). Never throws.
function kickLinkerIfDue_(waiting, force) {
  const props = PropertiesService.getScriptProperties();
  const last = +(props.getProperty('LINKER_LAST_KICK_MS') || 0);
  if (!force && Date.now() - last < LINKER_STATUS.KICK_EVERY_MINUTES * 60000) return '';
  const token = props.getProperty('GITHUB_TOKEN'), repo = props.getProperty('GITHUB_REPO');
  const stamp = Utilities.formatDate(new Date(), Session.getScriptTimeZone(), 'yyyy-MM-dd HH:mm');
  if (!token || !repo) { props.setProperty('LINKER_LAST_KICK', stamp + ' not sent: GITHUB_TOKEN / GITHUB_REPO missing'); return 'Linker not started: GitHub token missing.'; }
  let msg;
  try {
    const res = UrlFetchApp.fetch('https://api.github.com/repos/' + repo + '/dispatches', {
      method: 'post', contentType: 'application/json', muteHttpExceptions: true,
      headers: { Authorization: 'Bearer ' + token, Accept: 'application/vnd.github+json', 'X-GitHub-Api-Version': '2022-11-28' },
      payload: JSON.stringify({ event_type: 'draft-created', client_payload: { reason: 'rows waiting' } })
    });
    const code = res.getResponseCode();
    msg = code === 204 ? 'sent, ' + waiting + ' waiting' : 'failed ' + code + ': ' + res.getContentText().slice(0, 120);
    if (code === 204) props.setProperty('LINKER_LAST_KICK_MS', String(Date.now()));
  } catch (e) { msg = 'failed: ' + e.message; }
  props.setProperty('LINKER_LAST_KICK', stamp + ' ' + msg);
  return /^sent/.test(msg) ? 'Linker started for ' + waiting + ' waiting article(s).' : 'Could not start the linker (' + msg + ').';
}

// { postId: { status, links, dry, mode, runAt, notes, kept, added } } from the control sheet.
function readLinkerResults_(controlId) {
  const book = SpreadsheetApp.openById(controlId);
  const out = {};
  const rows = function (tab) {
    const sh = book.getSheetByName(tab);
    if (!sh || sh.getLastRow() < 2) return [];
    const vals = sh.getRange(1, 1, sh.getLastRow(), sh.getLastColumn()).getValues();
    const head = vals[0].map(function (h) { return String(h).trim().toLowerCase(); });
    return vals.slice(1).map(function (r) {
      const o = {};
      head.forEach(function (h, i) { o[h] = r[i]; });
      return o;
    });
  };
  const isTrue = function (v) { return v === true || String(v).toUpperCase() === 'TRUE'; };

  const errors = {};
  rows(LINKER_STATUS.PROCESSED_TAB).forEach(function (r) {
    const pid = String(r.post_id || '').trim();
    if (!/^\d+$/.test(pid)) return;
    if (String(r.status) === 'error' && !isTrue(r.dry_run)) errors[pid] = (errors[pid] || 0) + 1;
    const cur = { status: String(r.status || ''), links: +r.links_added || 0, dry: isTrue(r.dry_run),
                  mode: String(r.mode || 'draft'), runAt: String(r.run_at || ''), notes: String(r.notes || '') };
    const prev = out[pid];
    // A live result always beats a dry run; otherwise the newest row wins.
    if (!prev || (prev.dry && !cur.dry) || (prev.dry === cur.dry && cur.runAt >= prev.runAt)) out[pid] = cur;
  });
  Object.keys(errors).forEach(function (pid) { if (out[pid]) out[pid].errors = errors[pid]; });
  rows(LINKER_STATUS.CHECKS_TAB).forEach(function (r) {
    const pid = String(r.post_id || '').trim();
    if (out[pid]) { out[pid].kept = +r.links_still_present || 0; out[pid].added = +r.links_added || 0; }
  });
  return out;
}

function statusText_(res, published) {
  if (!res) return published ? 'Published before linking (backfill can add links)' : 'Waiting for the linker';
  const day = /^(\d{4})-(\d{2})-(\d{2})/.exec(res.runAt);
  const when = day ? ' · ' + (+day[3]) + ' ' + ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'][+day[2] - 1] : '';
  const how = res.mode === 'backfill' ? ' (after publishing)' : '';
  switch (res.status) {
    case 'linked':
      if (res.dry) return 'Dry run: ' + res.links + ' link(s) proposed, not applied' + when;
      return 'Linked: ' + res.links + ' link(s)' + how + when +
             (res.added ? ' · ' + res.kept + '/' + res.added + ' kept after publishing' : '');
    case 'no_links':
      return (res.dry ? 'Dry run: no suitable links' : 'Checked: no suitable links') + when;
    case 'skipped':
      return /publish/i.test(res.notes) ? 'Published before linking, will link it after publishing' + when : 'Skipped' + when;
    case 'retry_later':
      return 'Edited while linking, will retry' + when;
    case 'error':
      return (res.errors || 0) >= LINKER_STATUS.MAX_ERRORS
        ? 'Error ' + res.errors + ' times, needs a look' + when
        : 'Error, will retry automatically' + when;
    default:
      return res.status + when;
  }
}

// Fills the Internal Linking column on one tab. Returns { changed, waiting }.
function writeStatusColumn_(sheet, results) {
  const lastCol = sheet.getLastColumn(), lastRow = sheet.getLastRow();
  if (lastCol < 1 || lastRow < 2) return { changed: 0, waiting: 0 };
  const headers = sheet.getRange(1, 1, 1, lastCol).getValues()[0].map(function (h) { return String(h).trim().toLowerCase(); });
  const col = function (name) { const i = headers.indexOf(name.toLowerCase()); return i === -1 ? 0 : i + 1; };
  const dCol = col('Draft Link');
  if (!dCol) return { changed: 0, waiting: 0 };           // not a publishing tab

  let sCol = col(LINKER_STATUS.HEADER);
  if (!sCol) {                                            // add the header once, after the last header
    let last = 0;
    headers.forEach(function (h, i) { if (h !== '') last = i + 1; });
    const cell = sheet.getRange(1, last + 1);
    if (cell.getValue() !== '') return { changed: 0, waiting: 0 };
    styleHeaderLike_(sheet, dCol, last + 1);
    cell.setValue(LINKER_STATUS.HEADER);
    if (sheet.getColumnWidth(last + 1) < 200) sheet.setColumnWidth(last + 1, 260);
    sCol = last + 1;
  }

  const n = lastRow - 1;
  const drafts = sheet.getRange(2, dCol, n, 1).getValues();
  const lCol = col('Live Link'), pCol = col('Publishing Status');
  const lives = lCol ? sheet.getRange(2, lCol, n, 1).getValues() : null;
  const pubs = pCol ? sheet.getRange(2, pCol, n, 1).getValues() : null;
  const range = sheet.getRange(2, sCol, n, 1);
  const current = range.getValues();
  let changed = 0, waiting = 0;
  const next = current.map(function (row, i) {
    const m = /[?&](?:post|p)=(\d+)/.exec(String(drafts[i][0]));
    if (!m) return row;                                   // no draft yet: leave the cell as it is
    const published = (lives && String(lives[i][0]).trim() !== '') ||
                      (pubs && String(pubs[i][0]).trim().toLowerCase() === 'published');
    const text = statusText_(results[m[1]], published);
    if (/^Waiting|will retry|will link it/.test(text)) waiting++;
    if (String(row[0]) !== text) { changed++; return [text]; }
    return row;
  });
  if (changed) range.setValues(next);
  return { changed: changed, waiting: waiting };
}
