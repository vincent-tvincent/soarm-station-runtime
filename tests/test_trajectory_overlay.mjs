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
    state:'active', revision:11, path_space:'cartesian', frame_id:'base', tcp_frame:'tip', points_m:[[0,0,0],[.1,.2,.3]], ...changes});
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
  assert.equal(visiblePath().points_m,admitted.points_m);
  panel.trajectoryNext=0;
  const read=panel.refreshTrajectory();
  await panel.refreshTrajectory();assert.equal(requests.length,2);
  assert.equal(new URL(requests[1].url,'https://station.test').searchParams.get('known_revision'),'11');
  requests[1].resolve(plan({state:'unchanged',points_m:undefined}));await read;
  assert.equal(visiblePath().points_m,admitted.points_m);
  panel.trajectoryNext=0;
  const changed=panel.refreshTrajectory();
  const replaced=plan({revision:12,points_m:[[0,.1,.2],[.4,.5,.2]]});
  requests[2].resolve(replaced);await changed;
  assert.equal(visiblePath().points_m,replaced.points_m);
  state.operation_id=''; state.phase='IDLE'; await panel.refreshTrajectory();
  assert.equal(visiblePath(),null);
});

for (const event of ['hold','cancel','disconnect','arm change','session change','epoch change','overlay hidden']) {
  test(`late trajectory reply cannot revive a path after ${event}`, async()=>{
    const {panel,state,requests,plan,visiblePath}=fixture();
    const first=panel.refreshTrajectory(), old=plan();
    requests[0].resolve(old);await first;
    assert.equal(visiblePath().points_m,old.points_m);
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

test('plan geometry stays cached while encoder history and the commanded arm refresh on unchanged revisions',async()=>{
  const {panel,requests,plan,visiblePath}=fixture();
  const pose = tip=>({frame_id:'base',tcp:{frame:'tip',position_m:tip},gripper_percent:45,
    joints:[{name:'joint',position_m:tip}],segments:[{start_m:[0,0,0],end_m:tip}]});
  const firstRef=pose([.1,.2,.4]), nextRef=pose([.12,.23,.43]);
  const trace=[[[.03,.04,.35],[.05,.05,.36]],[[.08,.09,.38]]];
  async function load(value){
    panel.trajectoryNext=0;
    const work=panel.refreshTrajectory();requests.at(-1).resolve(value);await work;
    return visiblePath();
  }
  const incoming=plan({reference_geometry:firstRef,measured_segments_m:trace});
  let v=await load(incoming);
  assert.equal(v.reference_geometry,firstRef);assert.equal(v.measured_segments_m,trace);
  const update=plan({state:'unchanged',reference_geometry:nextRef,measured_segments_m:[...trace,[[.11,.2,.42]]]});
  delete update.points_m;
  v=await load(update);
  assert.equal(v.points_m,incoming.points_m);
  assert.equal(v.reference_geometry,nextRef);assert.equal(v.measured_segments_m,update.measured_segments_m);
  v=await load({...update,reference_geometry:null,measured_segments_m:[]});
  assert.equal(v.reference_geometry,null);assert.deepEqual(v.measured_segments_m,[]);
  v=await load({...update,frame_id:'different'});
  assert.equal(v.reference_geometry,null);assert.deepEqual(v.measured_segments_m,[]);
  v=await load({...update,reference_geometry:{...firstRef,gripper_percent:null},measured_segments_m:[[[0,0,NaN]]]});
  assert.equal(v.reference_geometry,null);assert.deepEqual(v.measured_segments_m,[]);
  v=await load({...update,path_space:undefined});
  assert.equal(v.path_space,undefined,'a response lacking path provenance cannot display a planned line');
  assert.equal(v.reference_geometry,nextRef);assert.equal(v.measured_segments_m,update.measured_segments_m);
  v=await load(plan({revision:12,path_space:'joint',points_m:[[.4,0,0],[.5,0,0]]}));
  assert.equal(v.path_space,'joint');
  assert.ok(v.revision===12 && v.reference_geometry===null && !v.measured_segments_m.length);
});

test('unadmitted TRAJECTORY status suppresses a manual draft until the operation ends',async()=>{
  const {panel,state,requests}=fixture();
  const calls=[];
  panel.fk.setTrajectory=(value,suppress)=>calls.push([value,suppress]);
  state.phase='PREPARING';
  const work=panel.refreshTrajectory();
  assert.deepEqual(calls.at(-1),[null,true]);
  requests[0].resolve({state:'none'});await work;
  assert.deepEqual(calls.at(-1),[null,true]);
  state.phase='HOLD';await panel.refreshTrajectory();
  assert.deepEqual(calls.at(-1),[null,undefined]);
});

test('static waypoint poses are cached by revision and confirmed indices never leak to a replacement',async()=>{
 const {panel,requests,plan,visiblePath}=fixture();
 const poses=[0,1].map(i=>({index:i,points_m:[[0,0,0],[.3,i*.02,.2]]}));
 async function read(data){panel.trajectoryNext=0;const work=panel.refreshTrajectory();requests.at(-1).resolve(data);await work;return visiblePath();}
 const first=plan({path_space:'joint',waypoint_count:2,waypoint_poses:poses,reached_waypoint_indices:[]});
 const unchanged=plan({path_space:'joint',state:'unchanged'});delete unchanged.points_m;
 let value=await read(first);
 assert.equal(value.waypoint_poses,poses);assert.deepEqual(value.reached_waypoint_indices,[]);
 value=await read({...unchanged,reached_waypoint_indices:[1,55]});
 assert.deepEqual(value.reached_waypoint_indices,[1]);assert.equal(value.waypoint_poses,poses);
 value=await read({...unchanged,reached_waypoint_indices:[]});
 assert.deepEqual(value.reached_waypoint_indices,[1]);
 value=await read({...first,revision:12,reached_waypoint_indices:[]});
 assert.deepEqual(value.reached_waypoint_indices,[]);
 value=await read({...first,revision:13,waypoint_poses:[poses[1],poses[0]]});
 assert.deepEqual(value.waypoint_poses,[]);
});
