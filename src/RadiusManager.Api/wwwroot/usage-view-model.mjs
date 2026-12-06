import { formatBytes } from './dashboard-utils.mjs';

// Convert only approved, already-authorized lab accounting fields for the React
// display. Never copy raw API responses, passwords, NAS secrets or credentials.
function displayCount(value) {
  if (value === null || value === undefined || value === '') return '—';
  const number = typeof value === 'string' && /^\d+$/.test(value.trim())
    ? Number(value.trim()) : value;
  return typeof number === 'number' && Number.isSafeInteger(number) && number >= 0
    ? number.toLocaleString('en-US') : '—';
}

function displayBytes(value) {
  if (value === null || value === undefined || value === '' ||
      !Number.isFinite(Number(value)) || Number(value) < 0) return '—';
  return formatBytes(value);
}

export function buildUsageViewSnapshot(username, result) {
  if (typeof username !== 'string' || !username.trim() ||
      !result || typeof result !== 'object' || Array.isArray(result)) {
    throw new TypeError('لا يمكن عرض استهلاك كرت دون رد صالح من الخادم.');
  }
  return {
    username,
    total: displayBytes(result.totalBytes),
    download: displayBytes(result.downloadBytes),
    upload: displayBytes(result.uploadBytes),
    sessions: displayCount(result.sessions),
    openSessions: displayCount(result.openSessions),
    staleSessions: displayCount(result.staleSessions),
    anomalousSessions: displayCount(result.anomalousSessions),
    duplicateCandidateGroups: displayCount(result.duplicateCandidateGroups),
    overlapCandidateIdentities: displayCount(result.overlapCandidateIdentities),
    observedNas: displayCount(result.observedNas),
    // Mirror LabUsageReport.IsClosedAndUnanomalous; contradictory or missing
    // evidence is never a closed report, even if reportIsFinal is true.
    finality: result.reportIsFinal === true
      && displayCount(result.sessions) !== '—' && displayCount(result.sessions) !== '0'
      && displayCount(result.openSessions) === '0'
      && displayCount(result.staleSessions) === '0'
      && displayCount(result.anomalousSessions) === '0'
      && displayCount(result.duplicateCandidateGroups) === '0'
      && displayCount(result.overlapCandidateIdentities) === '0'
      && result.billingVerified === false && result.quotaEnforced === false
      ? 'مغلق شكليا' : 'غير نهائي',
    warning: typeof result.warning === 'string' && result.warning.trim()
      ? result.warning : 'النتيجة استرشادية ولا تُستخدم لحساب الرصيد.',
    scope: 'lab-accounting-estimate',
  };
}

// Reconciliation evidence is a separate read-only snapshot, not a balance.
// Reject malformed scope/flags instead of silently presenting an empty list.
export function buildReconciliationViewSnapshot(username, result) {
  const fail = () => { throw new TypeError('تعذر التحقق من أدلة المصالحة.'); };
  if (typeof username !== 'string' || !/^lab_[a-f0-9]{12}$/.test(username) ||
      !result || result.username !== username || result.labOnly !== true ||
      result.reconciliationApplied !== false || result.billingVerified !== false ||
      result.quotaEnforced !== false || result.limit !== 100 ||
      typeof result.hasMore !== 'boolean' || !Array.isArray(result.groups) ||
      result.groups.length > 100 || (result.hasMore && result.groups.length !== 100) ||
      typeof result.overlapHasMore !== 'boolean' || !Array.isArray(result.overlapIdentities) ||
      result.overlapIdentities.length > 100 || (result.overlapHasMore && result.overlapIdentities.length !== 100)) fail();
  const count = value => Number.isSafeInteger(value) && value >= 0;
  const bytes = value => typeof value === 'number' && Number.isFinite(value) && value >= 0;
  const groups = result.groups.map(g => {
    if (!g || typeof g.nasIp !== 'string' || !g.nasIp ||
        typeof g.sessionId !== 'string' || !g.sessionId ||
        typeof g.startedAt !== 'string' || !Number.isFinite(Date.parse(g.startedAt)) ||
        !count(g.rows) || g.rows < 2 || !count(g.openRows) || g.openRows > g.rows ||
        !count(g.anomalousRows) || g.anomalousRows > g.rows ||
        !bytes(g.rawUploadBytes) || !bytes(g.rawDownloadBytes) ||
        !['identical-closed-snapshots', 'mixed-or-incomplete-snapshots'].includes(g.evidence) ||
        (g.evidence === 'identical-closed-snapshots' && (g.openRows !== 0 || g.anomalousRows !== 0))) fail();
    return {
      nasIp: g.nasIp, sessionId: g.sessionId, startedAt: new Date(g.startedAt).toISOString(),
      rows: displayCount(g.rows), openRows: displayCount(g.openRows),
      anomalousRows: displayCount(g.anomalousRows),
      rawUpload: displayBytes(g.rawUploadBytes), rawDownload: displayBytes(g.rawDownloadBytes),
      evidence: g.evidence === 'identical-closed-snapshots'
        ? 'لقطات مغلقة متطابقة' : 'لقطات مختلفة أو غير مكتملة',
    };
  });
  const seen = new Set();
  const overlapIdentities = result.overlapIdentities.map(g => {
    if (!g || typeof g.nasIp !== 'string' || !g.nasIp.trim() ||
        typeof g.sessionId !== 'string' || !g.sessionId.trim() ||
        typeof g.laterStartedAt !== 'string' || typeof g.priorEndAt !== 'string' ||
        !Number.isFinite(Date.parse(g.laterStartedAt)) ||
        !Number.isFinite(Date.parse(g.priorEndAt)) ||
        Date.parse(g.priorEndAt) <= Date.parse(g.laterStartedAt)) fail();
    const key = JSON.stringify([g.nasIp, g.sessionId]);
    if (seen.has(key)) fail();
    seen.add(key);
    return { nasIp: g.nasIp, sessionId: g.sessionId,
      laterStartedAt: new Date(g.laterStartedAt).toISOString(),
      priorEndAt: new Date(g.priorEndAt).toISOString() };
  });
  return { kind: 'ready', groups, hasMore: result.hasMore,
    overlapIdentities, overlapHasMore: result.overlapHasMore };
}
