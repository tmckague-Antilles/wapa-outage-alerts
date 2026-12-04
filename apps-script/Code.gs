/**
 * WAPA rotation emails -> WAPA Outage Watch.
 *
 * Runs in the Gmail account that gets WAPA ALERT emails. Every minute it looks for new
 * St. Thomas-St. John rotation emails, saves the newest few in the repo variable WAPA_EMAILS,
 * and starts a check so the 7A card and alerts update right away.
 *
 * Setup: paste this into a new project at script.google.com, add a Script Property
 * GITHUB_TOKEN (fine-grained token for this repo: Actions and Variables, Read and write),
 * then run setup() once and allow access.
 */
const REPO = 'tmckague-Antilles/wapa-outage-alerts';
const WORKFLOW = 'check.yml';
const QUERY = 'from:no-reply@viwapa.vi newer_than:2d';
const KEEP = 5;   // emails kept in the variable (each is about 3 KB; the limit is 48 KB)

function setup() {
  ScriptApp.getProjectTriggers().forEach(t => ScriptApp.deleteTrigger(t));
  ScriptApp.newTrigger('checkWapaMail').timeBased().everyMinutes(1).create();
  checkWapaMail();
}

function checkWapaMail() {
  const props = PropertiesService.getScriptProperties();
  const token = props.getProperty('GITHUB_TOKEN');
  if (!token) throw new Error('Add the GITHUB_TOKEN script property first.');
  const seen = JSON.parse(props.getProperty('SEEN') || '[]');
  const kept = JSON.parse(props.getProperty('EMAILS') || '[]');
  const fresh = [];

  GmailApp.search(QUERY, 0, 15).forEach(thread => thread.getMessages().forEach(m => {
    const id = m.getId();
    if (seen.indexOf(id) >= 0) return;
    seen.push(id);
    const text = rotationText(m.getPlainBody());
    if (text) fresh.push({ id: id, sent: m.getDate().toISOString(), subject: m.getSubject(), text: text });
  }));
  if (!fresh.length) {
    props.setProperty('SEEN', JSON.stringify(seen.slice(-100)));
    return;
  }

  const emails = kept.concat(fresh).sort((a, b) => a.sent < b.sent ? -1 : 1).slice(-KEEP);
  saveVariable(token, JSON.stringify(emails));
  github(token, 'post', `/actions/workflows/${WORKFLOW}/dispatches`, { ref: 'main' });
  // Only remember them once GitHub has them, so a failure is retried next minute.
  props.setProperty('EMAILS', JSON.stringify(emails));
  props.setProperty('SEEN', JSON.stringify(seen.slice(-100)));
}

/** The rotation part of a WAPA ALERT email, or '' if it has none. Drops the footer, which
 *  holds a personal unsubscribe link, and any other links. */
function rotationText(body) {
  let text = body.split(/To stop receiving/i)[0];
  text = text.replace(/<?https?:\/\/\S+>?/g, '');
  const sttj = /STT|St\.? Thomas/i.test(text);
  const hasRotation = /^\s*\d{1,2}(:\d\d)?\s*[AP]\.?M\.?\s*[-–—]/im.test(text) && /Feeder\s+\d/i.test(text);
  return sttj && hasRotation ? text.trim().slice(0, 8000) : '';
}

function saveVariable(token, value) {
  const body = { name: 'WAPA_EMAILS', value: value };
  const r = github(token, 'patch', '/actions/variables/WAPA_EMAILS', body, true);
  if (r.getResponseCode() === 404) github(token, 'post', '/actions/variables', body);
}

function github(token, method, path, payload, allow404) {
  const r = UrlFetchApp.fetch(`https://api.github.com/repos/${REPO}${path}`, {
    method: method,
    contentType: 'application/json',
    payload: JSON.stringify(payload),
    headers: {
      Authorization: 'Bearer ' + token,
      Accept: 'application/vnd.github+json',
      'X-GitHub-Api-Version': '2022-11-28',
    },
    muteHttpExceptions: true,
  });
  const code = r.getResponseCode();
  if (code >= 300 && !(allow404 && code === 404)) {
    throw new Error(`GitHub ${method.toUpperCase()} ${path}: ${code} ${r.getContentText().slice(0, 200)}`);
  }
  return r;
}
