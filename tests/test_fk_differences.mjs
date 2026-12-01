import test from 'node:test';
import assert from 'node:assert/strict';
import {FKView, JointIssueColors, jointPositionDifferences} from '../web/fk-view.js';

const joint = (name, position_m) => ({name, position_m});
const pose = joints => ({frame_id:'arm_base', units:{position:'m'}, joints});

test('position differences pair unique joint names rather than array indices and use physical 3D millimeters', () => {
  const measured = pose([joint('elbow',[0,0,0]), joint('wrist',[.1,0,0])]);
  const target = pose([joint('wrist',[.1,.012,0]), joint('elbow',[.003,0,.004])]);
  const before = structuredClone({measured,target});
  const differences = jointPositionDifferences(measured,target);
  assert.deepEqual(differences.map(d => [d.name,d.distance_mm]), [['elbow',5],['wrist',12]]);
  assert.deepEqual(differences[0].target,[.003,0,.004]);
  differences[0].target[0]=99;
  assert.deepEqual({measured,target},before);
});

test('missing or different frames and explicitly non-meter geometry cannot produce misleading connectors', () => {
  const measured = pose([joint('elbow',[0,0,0])]);
  const target = pose([joint('elbow',[1,0,0])]);
  for (const frame_id of [undefined,null,'','another_arm_base']) {
    assert.deepEqual(jointPositionDifferences(measured,{...target,frame_id}),[]);
  }
  assert.deepEqual(jointPositionDifferences({...measured,frame_id:undefined},{...target,frame_id:undefined}),[]);
  assert.deepEqual(jointPositionDifferences(measured,{...target,units:{position:'mm'}}),[]);
  assert.deepEqual(jointPositionDifferences(null,target),[]);
  assert.deepEqual(jointPositionDifferences(measured,null),[]);
});

test('coincident, missing, ambiguous and nonfinite joint positions are omitted without a distance limit', () => {
  const measured = pose([
    joint('same',[0,0,0]), joint('missing',[0,0,0]), joint('duplicate',[0,0,0]),
    joint('bad',[0,0,0]), joint('tiny',[0,0,0]), joint('far',[0,0,0]),
  ]);
  const target = pose([
    joint('same',[0,0,0]), joint('duplicate',[1,0,0]), joint('duplicate',[2,0,0]),
    joint('bad',[0,NaN,0]), joint('tiny',[1e-12,0,0]), joint('far',[100,0,0]),
  ]);
  const differences = jointPositionDifferences(measured,target);
  assert.deepEqual(differences.map(d=>d.name),['tiny','far']);
  assert.equal(differences[0].distance_mm,1e-9);
  assert.equal(differences[1].distance_mm,100000);
  for (const invalid of [null,[],[1,2],[1,2,3,4],[Infinity,0,0],['1',0,0]]) {
    assert.deepEqual(jointPositionDifferences(pose([joint('a',invalid)]),pose([joint('a',[0,0,0])])),[]);
  }
  assert.deepEqual(jointPositionDifferences(pose([joint('a',[0,0,0]),joint('a',[0,0,0])]),pose([joint('a',[1,0,0])])),[]);
});

class Element {
  constructor(tag='div') { this.tag=tag; this.attributes={}; this.children=[]; }
  setAttribute(name,value) { this.attributes[name]=String(value); }
  append(...children) { this.children.push(...children); }
  replaceChildren(...children) { this.children=[...children]; }
}
function documentFixture(t) {
  const previous=Object.getOwnPropertyDescriptor(globalThis,'document');
  Object.defineProperty(globalThis,'document',{configurable:true,value:{createElementNS:(_ns,tag)=>new Element(tag)}});
  t.after(()=>previous?Object.defineProperty(globalThis,'document',previous):delete globalThis.document);
}
function view(measured,target) {
  return Object.assign(Object.create(FKView.prototype),{
    geometry:measured,target,yaw:-.68,pitch:.42,zoom:1,svg:new Element('svg'),
  });
}

test('base-plane grid uses 2.5 cm cells and 10 cm majors that stay aligned through orbit and zoom', t => {
  documentFixture(t);
  const owner = view(null, null);
  function render() {
    owner.svg.replaceChildren();
    owner.drawFloorGrid();
    const [minor, major] = owner.svg.children;
    assert.equal(owner.svg.children.length, 2);
    assert.equal(minor.attributes.d.split('M').length - 1, 60);
    assert.equal(major.attributes.d.split('M').length - 1, 22);
    for (const [y, path] of [[0.025, minor], [0.1, major], [0, major]]) {
      const start = owner.project([-.5, y, 0]), end = owner.project([.5, y, 0]);
      const line = 'M' + start.x + ',' + start.y + 'L' + end.x + ',' + end.y;
      assert.ok(path.attributes.d.includes(line));
    }
    return minor;
  }
  const initial = render();
  owner.zoom = 1.7;
  assert.equal(render(), initial);
  owner.yaw += .6;
  assert.notEqual(render().attributes.d, initial.attributes.d);
});

test('connector tooltips keep the 3D distance when orbit changes the displayed separation', t => {
  documentFixture(t);
  const owner=view(pose([joint('elbow',[0,0,0])]),pose([joint('elbow',[.003,0,.004])]));
  owner.drawPositionDifferences();
  const first=owner.svg.children[0];
  assert.equal(first.attributes['data-distance-mm'],'5');
  assert.equal(first.children[0].textContent,'elbow · Position difference 5.00 mm (3D)');
  assert.equal(first.attributes.stroke,'#b45b54');
  assert.equal(first.attributes['stroke-dasharray'],'3 4');
  owner.yaw=.9; owner.pitch=-.7; owner.zoom=2;
  owner.svg.replaceChildren(); owner.drawPositionDifferences();
  const second=owner.svg.children[0];
  assert.notEqual(second.attributes.x2,first.attributes.x2);
  assert.equal(second.attributes['data-distance-mm'],first.attributes['data-distance-mm']);
  assert.equal(second.children[0].textContent,first.children[0].textContent);
});

test('difference lines render behind existing measured, target and fault layers', t => {
  documentFixture(t);
  const geometry = p => ({...pose([joint('elbow',p)]),position_m:p,tcp:{position_m:p},
    rotation_matrix:[[1,0,0],[0,1,0],[0,0,1]],segments:[{from:'base',to:'elbow',start_m:[0,0,0],end_m:p}]});
  const owner=view(geometry([.05,.03,.08]),geometry([.055,.04,.09]));
  const elements=new Map();
  owner.element={querySelector(selector){if(!elements.has(selector))elements.set(selector,new Element());return elements.get(selector);}};
  owner.issues=new JointIssueColors();
  owner.issues.update([{name:'elbow',motion_issue:{active:true,kind:'fault',state:'fault'}}]);
  owner.draw();
  const marks=owner.svg.children;
  const difference=marks.findIndex(n=>n.attributes.class==='fk-position-difference');
  const segment=marks.findIndex(n=>n.attributes['data-segment-to']==='elbow');
  assert.ok(difference>=0 && difference<segment);
  const segments=marks.filter(n=>n.attributes['data-segment-to']==='elbow');
  assert.deepEqual(segments.map(n=>[n.attributes.stroke,n.attributes['stroke-dasharray']]),[['#a5a5a0','5 5'],['#191919','']]);
  const circles=marks.filter(n=>n.tag==='circle');
  assert.deepEqual(circles.map(n=>n.attributes.fill),['#a5a5a0','#d9231b']);
  assert.equal(circles[1].attributes['data-issue'],'fault');
});

test('FK joint and accessible labels distinguish previous warnings from a simultaneous fault', t => {
  documentFixture(t);
  const tip=[.05,.03,.08];
  const geometry={...pose([joint('wrist',tip)]), position_m:tip,tcp:{position_m:tip},
    rotation_matrix:[[1,0,0],[0,1,0],[0,0,1]], segments:[]};
  const owner=view(geometry,null);
  const elements=new Map();
  owner.element={querySelector(selector){if(!elements.has(selector))elements.set(selector,new Element());return elements.get(selector);}};
  owner.issues=new JointIssueColors();
  const apply=motion_issue=>{
    const motor={name:'wrist',source_state:'measured',motion_issue};
    owner.motorRows=new Map([['wrist',motor]]); owner.issues.update([motor]); owner.draw();
    return owner.svg.children.find(n=>n.attributes['data-joint']==='wrist'&&n.tag==='circle');
  };
  let circle=apply({active:true,feedback_fresh:true,kind:'stall',code:'TRACKING_NOT_PROGRESSING'});
  assert.equal(circle.attributes.fill,'#805600');assert.match(circle.children[0].textContent,/Tracking warning/);
  circle=apply({state:'unknown',feedback_fresh:true});
  assert.equal(circle.attributes['data-severity'],'warning');
  assert.match(elements.get('.fk-status').textContent,/Previous tracking warning/);
  circle=apply({active:true,feedback_fresh:true,kind:'fault',code:'SERVO_PROTECTION'});
  assert.equal(circle.attributes.fill,'#d9231b');
  assert.ok(owner.svg.children.some(n=>n.tag==='circle'&&n.attributes.stroke==='#805600'));
  assert.match(circle.children[0].textContent,/Previous tracking warning/);
  assert.match(circle.children[0].textContent,/Servo protection/);
});

test('active native TCP path uses the measured view projection, orbits, and clears', t => {
  documentFixture(t);
  const p=[.05,.03,.08];
  const geometry={...pose([joint('elbow',p)]),position_m:p,tcp:{position_m:p,frame:'tip'},
    rotation_matrix:[[1,0,0],[0,1,0],[0,0,1]],segments:[]};
  const owner=view(geometry,null), elements=new Map();
  owner.element={querySelector(key){if(!elements.has(key))elements.set(key,new Element());return elements.get(key);}};
  owner.issues=new JointIssueColors();
  const plan={path_space:'cartesian',frame_id:'arm_base',tcp_frame:'tip',waypoint_count:2,points_m:[[0,.1,.2],[.05,.08,.22],[.1,.1,.25]]};
  const overlay=()=>owner.svg.children.find(n=>n.attributes.class==='fk-planned-trajectory');
  owner.setTrajectory(plan);
  assert.ok(overlay());assert.equal(elements.get('.fk-path-key').hidden,false);
  const before=overlay().attributes.points;
  assert.equal(overlay().children[0].textContent,'Planned path · 2 waypoints');
  owner.yaw+=.6;owner.draw();assert.notEqual(overlay().attributes.points,before);
  owner.setTrajectory({...plan,tcp_frame:'other'});assert.equal(overlay(),undefined);
  owner.setTrajectory({...plan,frame_id:'other'});assert.equal(overlay(),undefined);
  owner.setTrajectory(plan);owner.setTrajectory(null);assert.equal(overlay(),undefined);
  assert.equal(elements.get('.fk-path-key').hidden,true);
});

test('running path hides a distant manual draft, its difference lines and its impact on camera bounds', t=>{
  documentFixture(t);
  const geometry = p=>({...pose([joint('elbow',p)]),position_m:p,tcp:{position_m:p,frame:'tip'},
    rotation_matrix:[[1,0,0],[0,1,0],[0,0,1]],segments:[{from:'base',to:'elbow',start_m:[0,0,0],end_m:p}]});
  const measured=geometry([.35,.03,.2]),draft=geometry([-1.1,.8,.62]);
  const owner=view(measured,draft), elements=new Map();
  owner.element={querySelector(key){if(!elements.has(key))elements.set(key,new Element());return elements.get(key);}};
  owner.issues=new JointIssueColors();
  const hasDraft=()=>owner.svg.children.some(n=>n.attributes['stroke-dasharray']==='5 5');
  const hasDifference=()=>owner.svg.children.some(n=>n.attributes.class==='fk-position-difference');
  owner.draw();assert.ok(hasDraft() && hasDifference());
  owner.setTrajectory({path_space:'cartesian',frame_id:'arm_base',tcp_frame:'tip',waypoint_count:2,points_m:[[.35,.03,.2],[.38,.05,.23],[.39,.06,.24]]});
  const planBounds=owner.svg.attributes.viewBox;
  assert.equal(hasDraft(),false);assert.equal(hasDifference(),false);
  assert.equal(elements.get('.fk-target-key').hidden,true);assert.equal(elements.get('.fk-difference-key').hidden,true);
  assert.ok(owner.svg.children.some(n=>n.attributes.class==='fk-planned-trajectory'));
  owner.target=geometry([3.,2.,1.]);owner.draw();
  assert.equal(owner.svg.attributes.viewBox,planBounds,'draft must not shrink the measured/plan view');
  owner.setTrajectory(null);assert.ok(hasDraft() && hasDifference());
  assert.equal(elements.get('.fk-target-key').hidden,false);assert.equal(elements.get('.fk-difference-key').hidden,false);
  assert.notEqual(owner.svg.attributes.viewBox,planBounds);
});

test('scoped target geometry and segmented encoder trace replace only the manual draft during the plan',t=>{
  documentFixture(t);
  const geo = p=>({...pose([joint('wrist',p)]),position_m:p,tcp:{position_m:p,frame:'tip'},gripper_percent:42,
    rotation_matrix:[[1,0,0],[0,1,0],[0,0,1]],segments:[{from:'base',to:'wrist',start_m:[0,0,0],end_m:p}]});
  const actual=geo([.3,.02,.2]),draft=geo([-1.2,.8,-.5]),commanded=geo([.32,.03,.21]);
  const owner=view(actual,draft), elements=new Map();
  owner.element={querySelector(key){if(!elements.has(key))elements.set(key,new Element());return elements.get(key);}};
  owner.issues=new JointIssueColors();
  const scope={arm_id:'arm1',runtime_boot_id:'boot',controller_session:'sess',operation_id:'op',operation_epoch:4};
  const points=[[.30,.02,.2],[.35,.03,.23]],chunks=[[[.29,.02,.19],[.30,.02,.20]],[[.32,.025,.21]]];
  owner.poseScope={...scope};
  owner.setTrajectory({scope,path_space:'cartesian',frame_id:'arm_base',tcp_frame:'tip',waypoint_count:1,points_m:points,
                       reference_geometry:commanded,measured_segments_m:chunks});
  const byClass=kind=>owner.svg.children.filter(n=>n.attributes.class===kind);
  const targetSegment=()=>owner.svg.children.find(n=>n.attributes['data-pose-source']==='commanded');
  assert.equal(Number(targetSegment().attributes.x2),owner.project(commanded.tcp.position_m).x);
  assert.equal(owner.svg.children.some(n=>n.attributes['data-pose-source']==='draft'),false);
  assert.equal(Number(byClass('fk-position-difference')[0].attributes['data-distance-mm']),
    Math.hypot(.32-.30,.03-.02,.21-.20)*1000);
  assert.equal(byClass('fk-measured-path').length,2);
  assert.deepEqual(byClass('fk-measured-path').map(m=>m.tag),['polyline','circle']);
  assert.notEqual(byClass('fk-planned-trajectory')[0].attributes.stroke,byClass('fk-measured-path')[0].attributes.stroke);
  assert.equal(elements.get('.fk-target-key').textContent,'┄ Target');
  assert.equal(elements.get('.fk-target-key').hidden,false);
  assert.equal(elements.get('.fk-measured-path-key').hidden,false);
  for (const space of ['joint', undefined, 'unsupported']) {
    owner.setTrajectory({...owner.trajectory,path_space:space});
    const expectedPaths = space === 'joint' ? 1 : 0;
    assert.equal(byClass('fk-planned-trajectory').length,expectedPaths);
    assert.equal(byClass('fk-trajectory-end').length,expectedPaths);
    assert.equal(elements.get('.fk-path-key').hidden,space!=='joint');
    assert.equal(byClass('fk-measured-path').length,2);
    assert.equal(elements.get('.fk-measured-path-key').hidden,false);
    assert.equal(Number(targetSegment().attributes.x2),owner.project(commanded.tcp.position_m).x);
    assert.equal(targetSegment().attributes.stroke,'#a5a5a0');assert.equal(targetSegment().attributes['stroke-dasharray'],'5 5');
  }
  owner.poseScope={...scope,operation_epoch:5};owner.draw();
  assert.equal(targetSegment(),undefined);assert.equal(byClass('fk-measured-path').length,0);
  assert.equal(byClass('fk-planned-trajectory').length,0);
  owner.setTrajectory(null);
  assert.ok(owner.svg.children.some(n=>n.attributes['data-pose-source']==='draft'));
  assert.equal(elements.get('.fk-measured-path-key').hidden,true);
});


test('the planned joint path remains visible as measured arrivals retire individual target poses',t=>{
  documentFixture(t);
  const p=[.35,.02,.1],geometry={...pose([joint('wrist',p)]),position_m:p,tcp:{position_m:p,frame:'tip'},gripper_percent:40,
    rotation_matrix:[[1,0,0],[0,1,0],[0,0,1]],segments:[{from:'base',to:'wrist',start_m:[0,0,0],end_m:p}]};
  const owner=view(geometry,null), elements=new Map();
  owner.element={querySelector(key){if(!elements.has(key))elements.set(key,new Element());return elements.get(key);}};
  owner.issues=new JointIssueColors();
  const waypoints=[0,1,2].map(i=>({index:i,points_m:[[0,0,0],[.1,.01*i,.2],[.2,.01*i,.24]],
    jaw_points_m:[[.18,.01*i,.22],[.2,.01*i,.23]]}));
  const plan={frame_id:'arm_base',tcp_frame:'tip',revision:4,waypoint_count:3,path_space:'joint',
    points_m:[[.1,0,.1],[.2,.2,.22],[.25,.2,.22],[.3,.1,.1]],reference_geometry:geometry,
    measured_segments_m:[[[.19,.02,.11],[.21,.01,.12]]],waypoint_poses:waypoints,reached_waypoint_indices:[]};
  const mark=kind=>owner.svg.children.find(n=>n.attributes.class===kind);
  owner.setTrajectory(plan);
  assert.ok(mark('fk-planned-trajectory'));
  assert.ok(mark('fk-trajectory-end'));
  assert.ok(mark('fk-measured-path'));
  assert.equal(mark('fk-waypoint-targets').attributes['data-indices'],'0,1,2');
  assert.equal((mark('fk-waypoint-targets').attributes.d.match(/M/g)||[]).length,6,'three arm and three gripper-branch subpaths');
  owner.setTrajectory({...plan,reached_waypoint_indices:[1]});
  assert.equal(mark('fk-waypoint-targets').attributes['data-indices'],'0,2','schedule alone cannot retire a skipped earlier index');
  assert.ok(mark('fk-planned-trajectory'));
  owner.setTrajectory({...plan,path_space:'cartesian'});
  assert.ok(mark('fk-planned-trajectory'),'the admitted Cartesian path is visible immediately');
  assert.equal(mark('fk-waypoint-targets'),undefined);
  owner.setTrajectory({...plan,reached_waypoint_indices:[0,1,2]});
  assert.equal(mark('fk-waypoint-targets'),undefined);assert.equal(elements.get('.fk-waypoints-key').hidden,true);
  assert.ok(mark('fk-measured-path'));
  assert.ok(mark('fk-planned-trajectory'),'the path remains until the operation ends');
  owner.setTrajectory(null);assert.equal(mark('fk-waypoint-targets'),undefined);
  assert.equal(mark('fk-planned-trajectory'),undefined);assert.equal(mark('fk-trajectory-end'),undefined);
  assert.equal(mark('fk-measured-path'),undefined);assert.equal(elements.get('.fk-path-key').hidden,true);
});
