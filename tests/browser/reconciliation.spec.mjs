import {test,expect} from '@playwright/test';

// Mock only browser responses for synthetic fixture users. Actual API auth
// is independently asserted with Playwright's unmodified request context.
test('reconciliation renders evidence, rejects late card results and fails closed', async ({page,request})=>{
  const a='lab_0123456789ab', b='lab_abcdef012345';
  let release; const gate=new Promise(resolve=>{release=resolve;});
  let started; const waiting=new Promise(resolve=>{started=resolve;});
  let delayed=false, bad=false;
  const usage=(username)=>({username,totalBytes:1800,uploadBytes:600,downloadBytes:1200,
    sessions:2,openSessions:0,staleSessions:0,anomalousSessions:0,observedNas:1,
    duplicateCandidateGroups:1,overlapCandidateIdentities:1,reportIsFinal:false,warning:'مرشح للتكرار'});
  const group={nasIp:'192.0.2.246/32',sessionId:'fixture-session',startedAt:'2026-01-01T00:00:00Z',
    rows:2,openRows:0,anomalousRows:0,rawUploadBytes:600,rawDownloadBytes:1200,evidence:'identical-closed-snapshots'};
  await page.route('**/api/lab-accounts/*/usage',async route=>{
    const username=new URL(route.request().url()).pathname.split('/')[3];
    await route.fulfill({json:usage(username)});
  });
  await page.route('**/api/lab-accounts/*/reconciliation',async route=>{
    const username=new URL(route.request().url()).pathname.split('/')[3];
    if(delayed&&username===a){started();await gate;}
    await route.fulfill({json:{username:bad? a:username,groups:[group],limit:100,hasMore:false,
      labOnly:true,reconciliationApplied:false,billingVerified:false,quotaEnforced:false,
      overlapIdentities:[{nasIp:'192.0.2.246/32',sessionId:'overlap-fixture',laterStartedAt:'2026-01-01T00:00:01Z',priorEndAt:'2026-01-01T00:01:30Z'}],overlapHasMore:false}});
  });
  await page.goto('/');
  await expect(page.locator('#reactUsageReport')).toContainText('اختر كرتا');
  await page.evaluate(([a,b])=>{
    document.getElementById('dashboard').hidden=false;
    document.getElementById('loginPanel').hidden=true;
    for(const section of document.querySelectorAll('[data-page]')) section.hidden=section.id!=='view-accounting';
    const select=document.getElementById('usageAccount');
    select.replaceChildren(new Option(a,a),new Option(b,b));
    document.getElementById('loadUsage').disabled=false;
  },[a,b]);
  await page.locator('#loadUsage').click();
  const report=page.locator('#reactUsageReport');
  await expect(report).toContainText('لقطات مغلقة متطابقة');
  await expect(report).toContainText('fixture-session');
  await expect(report).toContainText('overlap-fixture');
  await expect(report).toContainText('غير نهائي');
  await expect(report).toContainText('لا دمج أو خصم');
  delayed=true;
  await page.locator('#loadUsage').click();
  await waiting;
  await page.locator('#usageAccount').selectOption(b);
  await expect(report).toContainText('اختر كرتا');
  const late=page.waitForResponse(r=>r.url().includes(a+'/reconciliation'));
  release();
  await late;
  await page.locator('#loadUsage').click();
  await expect(report.getByLabel('تقرير استهلاك كرت المختبر '+b)).toBeVisible();
  await expect(report.getByLabel('تقرير استهلاك كرت المختبر '+a)).toHaveCount(0);
  bad=true;
  await page.locator('#loadUsage').click();
  await expect(report).toContainText('تعذر التحقق من أدلة المصالحة');
  await expect(report).not.toContainText('fixture-session');
  await expect(report).not.toContainText('overlap-fixture');
  await expect(report).toContainText('غير نهائي');
  expect((await request.get('/api/lab-accounts/'+a+'/reconciliation')).status()).toBe(401);
});
