import { useEffect, useState } from 'react';

type ReconciliationGroup = {
  nasIp: string; sessionId: string; startedAt: string;
  rows: string; openRows: string; anomalousRows: string;
  rawUpload: string; rawDownload: string; evidence: string;
};
type OverlapIdentity = {
  nasIp: string; sessionId: string; laterStartedAt: string; priorEndAt: string;
};
type Reconciliation = { kind: 'error' } |
  { kind: 'ready'; groups: ReconciliationGroup[]; hasMore: boolean;
    overlapIdentities: OverlapIdentity[]; overlapHasMore: boolean };

type UsageSnapshot = {
  username: string;
  total: string;
  download: string;
  upload: string;
  sessions: string;
  openSessions: string;
  staleSessions: string;
  anomalousSessions: string;
  duplicateCandidateGroups: string;
  overlapCandidateIdentities: string;
  observedNas: string;
  finality: string;
  warning: string;
  scope: 'lab-accounting-estimate';
  reconciliation?: Reconciliation;
};
type UsageState =
  | { kind: 'unloaded' }
  | { kind: 'loading' }
  | { kind: 'error'; error: string }
  | { kind: 'success'; snapshot: UsageSnapshot };
const empty: UsageState = { kind: 'unloaded' };

function Metric({ title, value }: { title: string; value: string }) {
  return <div><span>{title}</span><strong>{value}</strong></div>;
}

function ReconciliationEvidence({ data }: { data?: Reconciliation }) {
  return <section aria-label="أدلة المصالحة المحاسبية" className="surface-card">
    <h3>أدلة المصالحة المحاسبية</h3>
    <p className="section-note">قراءة مستقلة عن إجمالي الاستهلاك، وقد تتغير البيانات بين الطلبين. تعرض القائمتان دليل تطابق البداية ودليل التداخل بصورة مستقلة؛ لا تجمع أعدادهما. لا دمج أو خصم للرصيد حتى عند تطابق اللقطات.</p>
    {data?.kind !== 'ready' ? <p role="status" className="warning-note">تعذر التحقق من أدلة المصالحة. أعد الاستعلام؛ لا تعتبر عدم ظهور التفاصيل دليلا على عدم التكرار.</p> :
      <>
        <h4>مجموعات تطابق بداية الجلسة</h4>
        {data.hasMore && <p role="status" className="warning-note">توجد مجموعات إضافية؛ المعروض أول 100 مجموعة فقط.</p>}
        {data.groups.length === 0 ? <p role="status">لم تظهر مجموعات مرشحة في قراءة الأدلة الحالية.</p> :
          <ul className="reconciliation-groups" style={{ listStyle: 'none', padding: 0, margin: 0 }}>
            {data.groups.map((group, index) => <li key={index} className="surface-card" style={{ marginBlock: '8px', overflowWrap: 'anywhere' }}>
              <p className="warning-note">{group.evidence}</p>
              <div className="usage-details">
                <Metric title="معرف الجلسة" value={group.sessionId} />
                <Metric title="NAS" value={group.nasIp} />
                <Metric title="بداية الجلسة (UTC)" value={group.startedAt} />
                <Metric title="عدد السجلات" value={group.rows} />
                <Metric title="المفتوحة" value={group.openRows} />
                <Metric title="الشاذة" value={group.anomalousRows} />
                <Metric title="الرفع الخام" value={group.rawUpload} />
                <Metric title="التنزيل الخام" value={group.rawDownload} />
              </div>
            </li>)}
          </ul>}
        <h4>أدلة تداخل الجلسات المغلقة</h4>
        <p className="section-note">دليل واحد لكل هوية NAS ومعرف جلسة مبلغ عنهما؛ ليس إثباتا لهوية واحدة أو قائمة بكل الفترات.</p>
        {data.overlapHasMore && <p role="status" className="warning-note">توجد هويات متداخلة إضافية؛ المعروض أول 100 هوية فقط.</p>}
        {data.overlapIdentities.length === 0 ? <p role="status">لم تظهر هويات متداخلة في قراءة الأدلة الحالية.</p> :
          <ul style={{ listStyle: 'none', padding: 0, margin: 0 }}>
            {data.overlapIdentities.map((item, index) => <li key={index} className="surface-card" style={{ marginBlock: '8px', overflowWrap: 'anywhere' }}>
              <div className="usage-details">
                <Metric title="معرف الجلسة" value={item.sessionId} />
                <Metric title="NAS" value={item.nasIp} />
                <Metric title="البداية اللاحقة (UTC)" value={item.laterStartedAt} />
                <Metric title="نهاية الفترة السابقة (UTC)" value={item.priorEndAt} />
              </div>
            </li>)}
          </ul>}
      </>}
  </section>;
}

/** Visual-only React 19 report. Authenticated API, CSRF and request ordering
 * remain owned by the NOC controller (app.mjs). Never display a final balance.
 */
export function UsageReport() {
  const [state, setState] = useState<UsageState>(empty);

  useEffect(() => {
    const update = (event: Event) => {
      const next = (event as CustomEvent<Partial<UsageState>>).detail;
      if (!next || typeof next.kind !== 'string') return;
      switch (next.kind) {
        case 'unloaded':
          setState({ kind: 'unloaded' });
          break;
        case 'loading':
          setState({ kind: 'loading' });
          break;
        case 'error':
          setState({ kind: 'error', error: typeof next.error === 'string'
            ? next.error : 'تعذر قراءة الاستهلاك.' });
          break;
        case 'success':
          if ('snapshot' in next && next.snapshot?.scope === 'lab-accounting-estimate') {
            setState({ kind: 'success', snapshot: next.snapshot });
          }
          break;
      }
    };
    window.addEventListener('radius-usage-updated', update);
    window.dispatchEvent(new Event('radius-usage-request'));
    return () => window.removeEventListener('radius-usage-updated', update);
  }, []);

  if (state.kind !== 'success') {
    const title = state.kind === 'loading'
      ? 'جار قراءة الاستهلاك'
      : state.kind === 'error' ? 'تعذر قراءة الاستهلاك' : 'اختر كرتا لعرض البيانات';
    const description = state.kind === 'error' ? state.error
      : state.kind === 'loading'
        ? 'جار قراءة سجلات المحاسبة من الخادم.'
        : 'سيظهر إجمالي الرفع والتنزيل وحالة سجلات الجلسات هنا.';
    return <div className="empty-illustration" role="status" aria-live="polite">
      <svg className="ico" aria-hidden="true"><use href="#i-chart" /></svg>
      <strong>{title}</strong><span>{description}</span>
    </div>;
  }

  const report = state.snapshot;
  return <div aria-label={'تقرير استهلاك كرت المختبر ' + report.username}>
    <div className="usage-kpis">
      <Metric title="إجمالي البيانات" value={report.total} />
      <Metric title="التنزيل" value={report.download} />
      <Metric title="الرفع" value={report.upload} />
    </div>
    <div className="usage-details">
      <Metric title="إجمالي الجلسات" value={report.sessions} />
      <Metric title="المفتوحة" value={report.openSessions} />
      <Metric title="القديمة" value={report.staleSessions} />
      <Metric title="سجلات غير سليمة" value={report.anomalousSessions} />
      <Metric title="مجموعات محتملة التكرار" value={report.duplicateCandidateGroups} />
      <Metric title="هويات جلسات مغلقة متداخلة" value={report.overlapCandidateIdentities} />
      <Metric title="عناوين NAS المرصودة" value={report.observedNas} />
      <Metric title="حالة السجل" value={report.finality} />
    </div>
    <p role="note" className="warning-note">{report.warning}</p>
    <p className="section-note">الأرقام استرشادية من radacct وليست رصيدا نهائيا أو دليلا على الاتصال الحي.</p>
    <ReconciliationEvidence data={report.reconciliation} />
  </div>;
}
