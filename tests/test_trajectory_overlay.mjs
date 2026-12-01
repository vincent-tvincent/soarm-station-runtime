import test from 'node:test';
import assert from 'node:assert/strict';
import {ManualPanel} from '../web/manual-panel.js';

function fixture() {
  const state = {runtime_boot_id:'b', controller_session:'s', operation_id:'outside-browser',
    operation_epoch:7, phase:'ACTIVE', operation_type:'TRAJECTORY', permission:true, feedback_valid:true};
  let path=null;
  const panel=Object.create(ManualPanel.prototype), requests=[];
  Object.assign(panel, {connected:true, arm:'arm1', poseVisible:true, visible:false, stateForArm:()=>state,
    fk:{setTrajectory(value){path=value;}},
    client:{connected:true, request(url){return new Promise((resolve,reject)=>requests.push({url,resolve,reject}));}}});
  const plan = (changes={})=>({scope:{arm_id:panel.arm, runtime_boot_id:state.runtime_boot_id,
    controller_session:state.controller_session, operation_id:state.operation_id, operation_epoch:state.operation_epoch},
    state:'active', revision:11, frame_id:'base', tcp_frame:'tip', points_m:[[0,0,0],[.1,.2,.3]], ...changes});
  return {panel, state, requests, plan, visiblePath:()=>path};
}

test('a browser observing an external trajectory requests the admitted plan and keeps unchanged geometry', async()=>{
  const {panel,state,requests,plan,visiblePath}=fixture();
  assert.equal(panel.client.currentOperation,undefined); // Another client owns the operation.
  const first=panel.refreshTrajectory(), admitted=plan();
  const url=new URL(requests[0].url,'https://station.test');
  assert.equal(url.pathname,'/api/manual/arm1/trajectory');
  assert.equal(url.searchParams.get('operation_id'),state.operation_id);
  assert.equal(url.searchParams.has('known_revision'),false);
  assert.equal(visiblePath(),null);
  requests[0].resolve(admitted);await first;
  assert.equal(visiblePath(),admitted);
  panel.trajectoryNext=0;
  const read=panel.refreshTrajectory();
  await panel.refreshTrajectory();assert.equal(requests.length,2);
  assert.equal(new URL(requests[1].url,'https://station.test').searchParams.get('known_revision'),'11');
  requests[1].resolve(plan({state:'unchanged',points_m:undefined}));await read;
  assert.equal(visiblePath(),admitted);
  panel.trajectoryNext=0;
  const changed=panel.refreshTrajectory();
  const replaced=plan({revision:12,points_m:[[0,.1,.2],[.4,.5,.2]]});
  requests[2].resolve(replaced);await changed;
  assert.equal(visiblePath(),replaced);
  state.operation_id=''; state.phase='IDLE'; await panel.refreshTrajectory();
  assert.equal(visiblePath(),null);
});

for (const event of ['hold','cancel','disconnect','arm change','session change','epoch change','overlay hidden']) {
  test(`late trajectory reply cannot revive a path after ${event}`, async()=>{
    const {panel,state,requests,plan,visiblePath}=fixture();
    const first=panel.refreshTrajectory(), old=plan();
    requests[0].resolve(old);await first;
    assert.equal(visiblePath(),old);
    panel.trajectoryNext=0;
    const pending=panel.refreshTrajectory();
    if (event==='hold')state.phase='HOLD';
    if (event==='cancel')Object.assign(state,{operation_id:'',operation_type:'NONE'});
    if (event==='disconnect')panel.client.connected=false;
    if (event==='arm change')panel.arm='arm2';
    if (event==='session change')state.controller_session='another-session';
    if (event==='epoch change')state.operation_epoch++;
    if (event==='overlay hidden')panel.poseVisible=false;
    await panel.refreshTrajectory();
    assert.equal(visiblePath(),null);
    requests[1].resolve({...old,revision:12});await pending;
    assert.equal(visiblePath(),null);
  });
}

test('unavailable, unverifiable or non-finite geometry never creates a TCP path',async()=>{
  for(const failure of ['network','wrong identity','missing points','bad points','missing frame','no path']){
    const {panel,requests,plan,visiblePath}=fixture();
    const pending=panel.refreshTrajectory(), result=plan();
    if(failure==='network')requests[0].reject(Error('Disconnected'));
    else {
      if(failure==='wrong identity')result.scope.operation_id='other';
      if(failure==='missing points')result.points_m=[];
      if(failure==='missing frame')result.frame_id='';
      if(failure==='bad points')result.points_m[0][0]=NaN;
      if(failure==='no path')result.state='none';
      requests[0].resolve(result);
    }
    await pending;
    assert.equal(visiblePath(),null,failure);
  }
});
