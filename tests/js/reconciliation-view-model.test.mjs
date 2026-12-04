import test from 'node:test';
import assert from 'node:assert/strict';
import { buildReconciliationViewSnapshot } from '../../src/RadiusManager.Api/wwwroot/usage-view-model.mjs';
const user = 'lab_0123456789ab';
const group = {nasIp:'192.0.2.246/32',sessionId:'synthetic-session',startedAt:'2026-01-01T00:00:00Z',
  rows:2,openRows:0,anomalousRows:0,rawUploadBytes:600,rawDownloadBytes:1200,
  evidence:'identical-closed-snapshots',class:'secret-must-not-cross'};
const response = (groups=[group]) => ({username:user,groups,limit:100,hasMore:false,labOnly:true,
  reconciliationApplied:false,billingVerified:false,quotaEnforced:false,secret:'ignored'});
test('reconciliation projects only approved evidence and never a balance',()=>{
  const view=buildReconciliationViewSnapshot(user,response());
  assert.deepEqual(view,{kind:'ready',hasMore:false,groups:[{nasIp:group.nasIp,sessionId:group.sessionId,
    startedAt:'2026-01-01T00:00:00.000Z',rows:'2',openRows:'0',anomalousRows:'0',
    rawUpload:'600 B',rawDownload:'1.17 KB',evidence:'لقطات مغلقة متطابقة'}]});
  assert.equal(JSON.stringify(view).includes('secret'),false);
  assert.equal(buildReconciliationViewSnapshot(user,response([{...group,openRows:1,evidence:'mixed-or-incomplete-snapshots'}])).groups[0].evidence,'لقطات مختلفة أو غير مكتملة');
  assert.deepEqual(buildReconciliationViewSnapshot(user,response([])),{kind:'ready',groups:[],hasMore:false});
});
test('unknown scope, unsafe flags and invalid evidence fail closed',()=>{
  for(const bad of [null,{...response(),username:'lab_000000000000'},{...response(),billingVerified:true},
    {...response(),quotaEnforced:true},{...response(),reconciliationApplied:true},{...response(),hasMore:true},
    response([{...group,openRows:1}]),response([{...group,rawUploadBytes:null}]),
    response([{...group,rows:1}]),response([{...group,evidence:'deduplicated'}]),
    response([{...group,startedAt:'invalid'}]),response(Array(101).fill(group))])
    assert.throws(()=>buildReconciliationViewSnapshot(user,bad));
  assert.equal(buildReconciliationViewSnapshot(user,{...response(Array(100).fill(group)),hasMore:true}).hasMore,true);
});
