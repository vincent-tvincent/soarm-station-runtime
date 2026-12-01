import { getTabView, setTabView } from "./camera-layout.js";

// A projected view of configured kinematics, following the original controller's SVG viewer.
const NS = "http://www.w3.org/2000/svg";
const DIFFERENCE_COLOR = "#b45b54";
const TRAJECTORY_COLOR = "#08726d";
const MEASURED_PATH_COLOR = "#7447a3";
const node = (tag, attrs = {}) => {
  const n = document.createElementNS(NS, tag);
  for (const [key, value] of Object.entries(attrs)) n.setAttribute(key, value);
  return n;
};
export function jointPositionDifferences(measured, target) {
  if (
    typeof measured?.frame_id !== "string" || !measured.frame_id ||
    measured.frame_id !== target?.frame_id ||
    [measured, target].some(g => g.units?.position && g.units.position !== "m")
  ) return [];
  const named = geometry => {
    const joints = new Map();
    for (const joint of Array.isArray(geometry.joints) ? geometry.joints : []) {
      if (typeof joint?.name !== "string" || !joint.name) continue;
      // Duplicate names are ambiguous, even when one duplicate has bad geometry.
      joints.set(joint.name, joints.has(joint.name) ? null : joint);
    }
    return joints;
  };
  const finitePoint = point => Array.isArray(point) && point.length === 3 && point.every(Number.isFinite);
  const actual = named(measured), desired = named(target), differences = [];
  for (const [name, joint] of actual) {
    const other = desired.get(name);
    if (!finitePoint(joint?.position_m) || !finitePoint(other?.position_m)) continue;
    const distance_mm = Math.hypot(...joint.position_m.map((value, axis) => other.position_m[axis] - value)) * 1000;
    if (!Number.isFinite(distance_mm) || distance_mm === 0) continue;
    differences.push({name, measured: [...joint.position_m], target: [...other.position_m], distance_mm});
  }
  return differences;
}
function isTrackingWarning(issue) {
  return issue.kind === 'stall' && issue.code === 'TRACKING_NOT_PROGRESSING';
}
export class JointIssueColors {
  constructor() {
    this.states = new Map();
  }
  update(motors = [], {stale = false} = {}) {
    for (const motor of motors) {
      if(typeof motor?.name !== 'string' || !motor.name)continue;
      const issue = motor.motion_issue;
      if (!issue) continue;
      const previous = this.states.get(motor.name);
      let pending = previous?.pending || (previous ? [previous] : []);
      if (issue.active === true && ["fault", "stall"].includes(issue.kind)) {
        pending = [
          ...pending.filter((item) => item.kind !== issue.kind || isTrackingWarning(item) !== isTrackingWarning(issue)),
          issue,
        ];
      } else if (!stale && !['stale','unavailable'].includes(motor.source_state) &&
        issue.feedback_fresh && Array.isArray(issue.clear_kinds)) {
        pending = pending.filter(
          (item) => !issue.clear_kinds.includes(item.kind),
        );
      }
      if (pending.length) {
        const primary =
          pending.find((item) => item.kind === "fault") || pending.find(item => !isTrackingWarning(item)) || pending.at(-1);
        this.states.set(motor.name, { ...primary, pending });
      } else this.states.delete(motor.name);
    }
    return this.states;
  }
  reset() {
    this.states.clear();
  }
}
export class JointIssueCache {
  constructor() {this.caches=new Map();this.sessions=new Map();}
  forArm(armId,controllerSession='') {
    const session=typeof controllerSession==='string' && controllerSession
      ?controllerSession:this.sessions.get(armId)||'';
    const previous=this.sessions.get(armId)||'';
    if(session && session!==previous) {
      this.caches.delete(JSON.stringify([armId,previous]));
      this.sessions.set(armId,session);
    }
    const key=JSON.stringify([armId,session]);
    if(!this.caches.has(key))this.caches.set(key,new JointIssueColors());
    return this.caches.get(key);
  }
  update(armId,controllerSession,motors=[],options={}) {
    const issues=this.forArm(armId,controllerSession);issues.update(motors,options);return issues;
  }
}
function issueLabel(issue) {
  if(isTrackingWarning(issue))return 'Tracking warning';
  if(['REFERENCE_OUTSIDE_ENVELOPE','TRACKING_ENVELOPE_LOST'].includes(issue.code))return 'Tracking blocked';
  if(issue.kind==='stall')return 'Tracking stalled';
  return {SERVO_PROTECTION:'Servo protection',FEEDBACK_ERROR:'Feedback error',
    CALIBRATION_MISMATCH:'Calibration fault'}[issue.code] || 'Reported fault';
}
function issueDetail(issue, label) {
  const error=Number.isFinite(issue.tracking_error)?
    `tracking error ${issue.tracking_error.toFixed(3)} ${issue.tracking_error_unit==='percent'?'%':issue.tracking_error_unit||''}`.trim():null;
  const category=isTrackingWarning(issue)?issue.code:[issue.kind,issue.code].filter(Boolean).join(' · ');
  return [`${label} (${category})`,issue.reason,
    error,issue.source?'source '+issue.source:null].filter(Boolean).join(' · ');
}
export function motorIssuePresentation(motor,states,{stale=false}={}) {
  const current=motor?.motion_issue,latched=states?.get(motor?.name);
  const pending=latched?.pending || (latched?[latched]:[]);
  const unavailable=stale || ['stale','unavailable'].includes(motor?.source_state);
  if(pending.length) {
    const reports=pending.map(issue=>{
      const retained=unavailable || !current?.feedback_fresh || current.active!==true ||
        current.kind!==issue.kind || current.code!==issue.code;
      const severity=isTrackingWarning(issue)?'warning':'error';
      const label=retained
        ? severity==='warning'?'Previous tracking warning':issueLabel(issue)+' · retained'
        : issueLabel(issue);
      const detail=issueDetail(issue,label)+(severity==='warning'?' · Advisory only. Valid motion commands can continue.':'')+
        (retained?' · Retained report; awaiting fresh tracking or health confirmation.':'');
      return {active:true,kind:issue.kind,state:retained?'retained':'active',severity,label,detail};
    });
    const primary=reports[pending.findIndex(issue=>issue.kind===latched.kind && issue.code===latched.code)];
    return {...primary, reports, detail:reports.map(report=>report.detail).join(' / ')};
  }
  if(!unavailable && current?.state==='clear' && current.feedback_fresh && current.clear_kinds?.length)
    return {active:false,kind:null,state:'clear',label:'Following',detail:current.reason||'Fresh following feedback reported.'};
  return {active:false,kind:null,state:unavailable?'stale':'unknown',label:unavailable?'Status stale':'Not reported',
    detail:unavailable?'Motion issue status is stale or unavailable.':current?.reason||'No motor-specific motion issue observation was reported.'};
}
const NORMAL_HOLD_REASONS = new Set(['OPERATOR_HOLD','OPERATOR_STOP','PERMISSION_REVOKED',
  'SOURCE_STOP','CONTROL_OWNER_DISCONNECTED','CANCELED','CANCELLED','SHUTDOWN','PATH_COMPLETE',
  'TORQUE_DISABLED','TORQUE_ENABLED','TORQUE_CHANGE','TORQUE_TRANSITION']);
export function operationHealthSummary({arm={},motors=[],issues=new Map(),stale=false,connected=true,recordError='',inference=[]}={}) {
  const fresh=connected&&!stale;
  const current=motors.filter(m=>fresh&&!['stale','unavailable'].includes(m.source_state));
  const mean=field=>{
    const values=current.map(m=>m[field]).filter(Number.isFinite);
    return {value:values.length?values.reduce((a,b)=>a+b,0)/values.length:null,count:values.length,total:motors.length};
  };
  const torqueValues=current.map(m=>m.torque_enabled).filter(v=>typeof v==='boolean');
  const mixed=torqueValues.includes(true)&&torqueValues.includes(false);
  const torque=!fresh?'Unknown':mixed?'Mixed':torqueValues.length&&torqueValues.length===motors.length
    ?torqueValues[0]?'On':'Off':'Unknown';
  const reports=[];
  for(const motor of motors) {
    const issue=motorIssuePresentation(motor,issues,{stale:!fresh});
    const errors=issue.reports?.filter(report=>report.severity==='error') || [];
    if(errors.length)reports.push(`${motor.name}: ${errors.map(report=>report.detail).join(' / ')}`);
  }
  const fault=typeof arm.fault==='string'?arm.fault.trim():'';
  if(arm.phase==='FAULT'||fault&&!NORMAL_HOLD_REASONS.has(fault)){
    const message=fault||'Runtime fault';if(!reports.some(report=>report.includes(message)))reports.push(message);
  }
  if(recordError)reports.push('Motor telemetry: '+recordError);
  for(const status of inference){if(status.level>=2)reports.push(`${status.name||'Inference'}: ${status.message||'Error reported'}`);}
  return {temperature:mean('temperature_c'),voltage:mean('voltage_v'),
    torque:{value:torque,detail:!fresh?'Torque feedback is stale or unavailable':`${torqueValues.filter(Boolean).length} on / ${torqueValues.length} known / ${motors.length} motors`},
    errors:{value:reports.length?`${reports.length} issue${reports.length===1?'':'s'}`:!connected?'Offline':stale?'Stale':!motors.length?'Unknown':'None',
      active:reports.length>0,detail:reports.length?reports.join('\n'):!fresh?'Waiting for current health feedback':'No current errors reported by the runtime or motors'}};
}
export class FKView {
  constructor(element) {
    this.element = element;
    this.issueCaches = new JointIssueCache();
    this.issues = this.issueCaches.forArm('');
    this.armId = "";
    this.controllerSession = "";
    const view = getTabView('fk-orbit');
    this.yaw = Number.isFinite(view?.yaw) ? view.yaw : -0.68;
    this.pitch = Number.isFinite(view?.pitch) && Math.abs(view.pitch) <= 1.25 ? view.pitch : 0.42;
    this.zoom = Number.isFinite(view?.zoom) && view.zoom >= .5 && view.zoom <= 2.2 ? view.zoom : 1;
    const saveView = () => setTabView('fk-orbit', {yaw:this.yaw, pitch:this.pitch, zoom:this.zoom});
    element.innerHTML = `<div class="panel-subheading"><h3>Arm pose</h3><div class="fk-jacobian" id="ik-mobility" title="Measured arm conditioning: 0 = singular; nearer 1 = more balanced motion."><span>Conditioning</span><strong id="ik-conditioning-value">—</strong><span id="ik-mobility-detail" class="sr-only">Measured pose</span></div><button type="button" class="text-button" data-reset>Reset view</button></div>
      <div class="fk-viewport">
        <div class="fk-stage" tabindex="0" aria-label="Arm pose. Drag to orbit, scroll to zoom, double-click to reset.">
          <svg viewBox="0 0 420 300" role="img" aria-label="Measured robot joint positions"></svg>
          <span class="fk-empty">Waiting for measured pose</span>
        </div>
      </div>
      <div class="fk-legend"><span>— Measured</span><span class="muted fk-target-key">┄ Target</span><span class="fk-path-key" hidden style="color:${TRAJECTORY_COLOR}">━ Planned path</span><span class="fk-waypoints-key" hidden>━ Waypoint targets</span><span class="fk-measured-path-key" hidden style="color:${MEASURED_PATH_COLOR}">┄ Measured path</span><span class="fk-warning-key">● Tracking warning</span><span class="fk-alert-key">● Fault / stall</span><span class="fk-difference-key" style="display:inline-flex;align-items:center;gap:4px"><svg width="18" height="10" viewBox="0 0 18 10" aria-hidden="true"><line x1="0" y1="5" x2="18" y2="5" stroke="${DIFFERENCE_COLOR}" stroke-width="1.1" stroke-dasharray="3 4"/></svg>Position difference</span></div><div class="fk-readout"></div><p class="detail-note fk-status">Drag to orbit · scroll to zoom</p>`;
    this.svg = element.querySelector("svg");
    this.stage = element.querySelector(".fk-stage");
    const reset = () => {
      this.yaw = -0.68;
      this.pitch = 0.42;
      this.zoom = 1;
      saveView();
      this.draw();
    };
    element.querySelector("[data-reset]").onclick = reset;
    this.stage.ondblclick = reset;
    this.stage.onpointerdown = (e) => {
      if (e.button !== 0) return;
      this.drag = { x: e.clientX, y: e.clientY };
      this.stage.setPointerCapture(e.pointerId);
    };
    this.stage.onpointermove = (e) => {
      if (!this.drag) return;
      this.yaw += (e.clientX - this.drag.x) * 0.012;
      this.pitch = Math.max(
        -1.25,
        Math.min(1.25, this.pitch + (e.clientY - this.drag.y) * 0.009),
      );
      this.drag = { x: e.clientX, y: e.clientY };
      this.draw();
    };
    this.stage.onpointerup = this.stage.onpointercancel = this.stage.onlostpointercapture = () => {
      if (this.drag) saveView();
      this.drag = null;
    };
    this.stage.addEventListener(
      "wheel",
      (e) => {
        e.preventDefault();
        this.zoom = Math.max(
          0.5,
          Math.min(2.2, this.zoom * Math.exp(-e.deltaY * 0.0012)),
        );
        saveView();
        this.draw();
      },
      { passive: false },
    );
    this.stage.onkeydown = (e) => {
      if (
        !["ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown", "Home"].includes(
          e.key,
        )
      )
        return;
      e.preventDefault();
      e.stopPropagation();
      if (e.key === "Home") reset();
      else {
        this.yaw +=
          e.key === "ArrowRight" ? 0.08 : e.key === "ArrowLeft" ? -0.08 : 0;
        this.pitch = Math.max(
          -1.25,
          Math.min(
            1.25,
            this.pitch +
              (e.key === "ArrowDown" ? 0.08 : e.key === "ArrowUp" ? -0.08 : 0),
          ),
        );
        saveView();
        this.draw();
      }
    };
  }
  resetArm(armId = "",controllerSession = "") {
    this.armId = armId;
    this.controllerSession=controllerSession;
    this.issues = this.issueCaches.forArm(armId,controllerSession);
    this.motorRows = new Map();
    this.geometry = null;
    this.trajectory = null;
    this.suppressDraft = false;
    this.poseScope = null;
    this.target = null;
    this.draw();
  }
  update(geometry, target, motors, stale = false, overlayLabel = "Target",observation = {}) {
    this.overlayLabel = overlayLabel;
    this.poseScope = observation.scope;
    this.geometry = geometry;
    this.target = target;
    if(observation.armId && observation.armId!==this.armId)this.controllerSession='';
    this.armId=observation.armId||this.armId;
    this.controllerSession=observation.controllerSession||this.controllerSession;
    this.issues=this.issueCaches.update(this.armId,this.controllerSession,motors,{stale});
    this.motorRows=new Map((motors || []).map(motor=>[motor.name,motor]));
    this.stale = stale;
    this.draw();
  }
  project(p) {
    const [x, y, z] = p,
      cy = Math.cos(this.yaw),
      sy = Math.sin(this.yaw),
      cp = Math.cos(this.pitch),
      sp = Math.sin(this.pitch);
    return {
      // Right/up/back form one right-handed camera basis. Positive pitch views
      // the arm from above; larger depth is nearer for the painter ordering.
      x: 210 + (-cy * x + sy * y) * 650,
      y: 245 - (cp * z - sp * (sy * x + cy * y)) * 650,
      depth: cp * (sy * x + cy * y) + sp * z,
    };
  }
  line(a, b, attributes) {
    const p = this.project(a),
      q = this.project(b);
    this.svg.append(
      node("line", { x1: p.x, y1: p.y, x2: q.x, y2: q.y, ...attributes }),
    );
  }
  drawFloorGrid() {
    // Zoom and telemetry only change the SVG viewBox or arm geometry.
    // Reproject the floor only when the camera orbits.
    if (this.floorGrid?.yaw !== this.yaw || this.floorGrid?.pitch !== this.pitch) {
      const spacingM = 0.025;
      const halfSteps = 20;
      const extentM = halfSteps * spacingM;
      const minor = [], major = [];
      const xy = (x, y) => {
        const p = this.project([x, y, 0]);
        return `${p.x},${p.y}`;
      };
      for (let step = -halfSteps; step <= halfSteps; step++) {
        const offset = step * spacingM;
        const lines = step % 4 === 0 ? major : minor;
        lines.push(`M${xy(-extentM, offset)}L${xy(extentM, offset)}`,
                   `M${xy(offset, -extentM)}L${xy(offset, extentM)}`);
      }
      const path = (lines, stroke, width) => node("path", {
        d: lines.join(" "), fill: "none", stroke, "stroke-width": width,
        "vector-effect": "non-scaling-stroke", "pointer-events": "none", "aria-hidden": "true",
      });
      this.floorGrid = {yaw: this.yaw, pitch: this.pitch,
        paths: [path(minor, "#e9e9e6", 0.7), path(major, "#d5d5d0", 1)]};
    }
    this.svg.append(...this.floorGrid.paths);
  }
  frameAxes(origin, rotation, length) {
    return ["X", "Y", "Z"].map((label, axis) => ({
      label,
      origin,
      end: origin.map((value, row) => value + length * rotation[row][axis]),
    }));
  }
  drawAxes(axes, frame) {
    for (const { label, origin, end } of axes) {
      this.line(origin, end, {
        stroke: "#aaa",
        "stroke-width": 1,
        "data-frame": frame,
        "data-axis": label,
      });
      const q = this.project(end),
        t = node("text", {
          x: q.x + 5,
          y: q.y - 4,
          fill: "#767671",
          "font-size": 10,
          "data-frame": frame,
        });
      t.textContent = label;
      this.svg.append(t);
    }
  }
  setTrajectory(plan, suppressDraft = !!plan) {
    if (this.trajectory === plan && this.suppressDraft === suppressDraft) return;
    this.trajectory = plan;
    this.suppressDraft = suppressDraft;
    this.draw();
  }
  drawPositionDifferences(target = this.target) {
    for (const difference of jointPositionDifferences(this.geometry, target)) {
      const a = this.project(difference.measured), b = this.project(difference.target);
      const connector = node("line", {
        x1: a.x, y1: a.y, x2: b.x, y2: b.y,
        stroke: DIFFERENCE_COLOR,
        "stroke-width": 1.1,
        "stroke-dasharray": "3 4",
        "stroke-opacity": 0.8,
        "vector-effect": "non-scaling-stroke",
        class: "fk-position-difference",
        "data-joint": difference.name,
        "data-distance-mm": difference.distance_mm,
      });
      const title = node("title");
      title.textContent = `${difference.name} · Position difference ${difference.distance_mm.toPrecision(3)} mm (3D)`;
      connector.append(title);
      this.svg.append(connector);
    }
  }
  draw() {
    this.svg.replaceChildren();
    const baseAxes = this.frameAxes(
      [0, 0, 0],
      [
        [1, 0, 0],
        [0, 1, 0],
        [0, 0, 1],
      ],
      0.09,
    );
    const eeAxes = this.geometry
      ? this.frameAxes(
          this.geometry.tcp.position_m,
          this.geometry.rotation_matrix,
          0.06,
        )
      : [];
    const operation = this.trajectory?.scope;
    const identityMatches = !operation || ['arm_id','runtime_boot_id','controller_session','operation_id','operation_epoch']
      .every(key=>this.poseScope?.[key] === operation[key]);
    const plan = this.geometry && this.trajectory && identityMatches &&
      this.trajectory.frame_id === this.geometry.frame_id && this.trajectory.tcp_frame === this.geometry.tcp?.frame
      ? this.trajectory : null;
    const comparisonTarget = this.suppressDraft ? plan?.reference_geometry : this.target;
    const showPlanned = plan && ['joint','cartesian'].includes(plan.path_space);
    const planned = showPlanned ? plan.points_m.map(point => this.project(point)) : [];
    const observed = (plan?.measured_segments_m || []).map(segment => segment.map(point => this.project(point)));
    const reached = new Set(plan?.reached_waypoint_indices);
    const remaining = plan?.path_space === 'joint'
      ? (plan.waypoint_poses || []).filter(pose=>!reached.has(pose.index)) : [];
    const ghosts = remaining.flatMap(pose=>[pose.points_m,pose.jaw_points_m || []]
      .filter(chain=>chain.length>1).map(chain=>chain.map(point=>this.project(point))));
    const points = [
      ...planned, ...observed.flat(), ...ghosts.flat(),
      this.project([0, 0, 0]),
      ...[this.geometry, comparisonTarget]
        .filter(Boolean)
        .flatMap((g) =>
          g.segments.flatMap((s) => [
            this.project(s.start_m),
            this.project(s.end_m),
          ]),
        ),
      ...[...baseAxes, ...eeAxes].flatMap(({ origin, end }) => [
        this.project(origin),
        this.project(end),
      ]),
    ];
    const xs = points.map((p) => p.x),
      ys = points.map((p) => p.y);
    const minX = Math.min(...xs),
      maxX = Math.max(...xs),
      minY = Math.min(...ys),
      maxY = Math.max(...ys);
    const width = Math.max(130, maxX - minX + 55) / this.zoom,
      height = Math.max(130, maxY - minY + 40) / this.zoom;
    this.svg.setAttribute(
      "viewBox",
      `${(minX + maxX - width) / 2} ${(minY + maxY - height) / 2} ${width} ${height}`,
    );
    this.drawFloorGrid();
    this.drawAxes(baseAxes, "base");
    // Difference lines sit behind the existing arm strokes and joint markers.
    if (comparisonTarget) this.drawPositionDifferences(comparisonTarget);
    const targetKey=this.element.querySelector('.fk-target-key');
    targetKey.textContent='┄ '+(this.suppressDraft?'Target':this.overlayLabel || 'Target');
    targetKey.title=this.suppressDraft?'Current commanded joint positions and gripper opening':'';
    targetKey.hidden=this.suppressDraft && !comparisonTarget;
    this.element.querySelector('.fk-difference-key').hidden=this.suppressDraft && !comparisonTarget;
    const pathKey = this.element.querySelector('.fk-path-key');
    pathKey.hidden = !showPlanned;
    pathKey.title = plan?.path_space === 'joint'
      ? 'Gripper path calculated by forward kinematics along the admitted joint trajectory.'
      : 'Gripper path along the admitted Cartesian trajectory.';
    const waypointsKey=this.element.querySelector('.fk-waypoints-key');
    waypointsKey.hidden=!remaining.length;
    if (remaining.length) {
      waypointsKey.textContent=`━ Waypoint targets · ${remaining.length}`;
      // One subpath per native waypoint. Their alpha does not accumulate at crossings.
      const outline=node('path',{d:ghosts.map(chain=>chain.map((p,i)=>`${i?'L':'M'}${p.x.toFixed(2)} ${p.y.toFixed(2)}`).join(' ')).join(' '),
        fill:'none',stroke:'#6e7b86','stroke-opacity':.43,'stroke-width':1.2,
        'stroke-linejoin':'round','vector-effect':'non-scaling-stroke',class:'fk-waypoint-targets',
        'data-count':remaining.length,'data-indices':remaining.map(pose=>pose.index).join(',')});
      const title=node('title');title.textContent=`Waypoint targets · ${remaining.length} awaiting measured arrival`;
      outline.append(title);this.svg.append(outline);
    }
    if (showPlanned) {
      const line = node('polyline', {
        points:planned.map(p=>`${p.x},${p.y}`).join(' '), fill:'none', stroke:TRAJECTORY_COLOR,
        'stroke-width':2, 'stroke-linejoin':'round', 'vector-effect':'non-scaling-stroke',
        class:'fk-planned-trajectory',
      });
      const title = node('title');
      title.textContent = `Planned path · ${plan.waypoint_count} waypoint${plan.waypoint_count===1?'':'s'}`;
      line.append(title);
      this.svg.append(line);
      const end = planned.at(-1);
      this.svg.append(node('circle',{cx:end.x,cy:end.y,r:3,fill:'white',stroke:TRAJECTORY_COLOR,
        'stroke-width':1.5,'vector-effect':'non-scaling-stroke',class:'fk-trajectory-end'}));
    }
    this.element.querySelector('.fk-measured-path-key').hidden = !observed.length;
    for (const segment of observed) {
      const mark = segment.length > 1
        ? node('polyline',{points:segment.map(p=>`${p.x},${p.y}`).join(' '),fill:'none',
            stroke:MEASURED_PATH_COLOR,'stroke-width':2,'stroke-dasharray':'4 3','stroke-linecap':'round',
            'vector-effect':'non-scaling-stroke',class:'fk-measured-path'})
        : node('circle',{cx:segment[0].x,cy:segment[0].y,r:1.8,fill:MEASURED_PATH_COLOR,class:'fk-measured-path'});
      const title=node('title');title.textContent='Measured path · encoder feedback';
      mark.append(title);this.svg.append(mark);
    }
    const presentations = new Map();
    for (const name of this.issues.states.keys()) {
      const motor = this.motorRows?.get(name) || {name};
      presentations.set(name, motorIssuePresentation(motor, this.issues.states, {stale: this.stale}));
    }
    const drawGeometry = (g, target) => {
      if (!g) return;
      const color = target ? "#a5a5a0" : "#191919";
      // Include the wrist-to-tool-tip segment as well as the gripper branch.
      for (const s of [...g.segments].sort(
        (a, b) =>
          this.project(a.start_m).depth +
          this.project(a.end_m).depth -
          (this.project(b.start_m).depth + this.project(b.end_m).depth),
      ))
        this.line(s.start_m, s.end_m, {
          stroke: color,
          "stroke-width": target ? 3 : 4,
          "stroke-dasharray": target ? "5 5" : "",
          "stroke-linecap": "round",
          "data-pose-source": target ? (this.suppressDraft ? "commanded" : "draft") : "measured",
          "data-segment-to": s.to,
          "data-segment-role": s.role || "link",
        });
      for (const j of g.joints) {
        const p = this.project(j.position_m);
        const issue = !target && presentations.get(j.name);
        if (issue?.severity === 'error' && issue.reports.some(report=>report.severity === 'warning')) {
          this.svg.append(node("circle", {cx:p.x, cy:p.y, r:8, fill:"none",
            stroke:"#805600", "stroke-width":1.5, "aria-hidden":"true"}));
        }
        const c = node("circle", {
          cx:p.x, cy:p.y, r:target ? 3.5 : 5.5,
          fill:issue ? (issue.severity === 'warning' ? "#805600" : "#d9231b") : color,
          "data-joint": j.name, "data-issue": issue?.kind || "none",
          "data-severity":issue?.severity || "none",
        });
        const title = node("title");
        title.textContent = issue ? j.name + " · " + issue.detail : j.name;
        c.append(title);
        this.svg.append(c);
      }
    };
    drawGeometry(comparisonTarget, true);
    drawGeometry(this.geometry, false);
    this.drawAxes(eeAxes, "ee");
    this.element.querySelector(".fk-empty").hidden = !!this.geometry;
    const g = this.geometry,
      values = g?.position_m;
    this.element.querySelector(".fk-readout").textContent = values
      ? `X ${(values[0] * 1000).toFixed(0)}   Y ${(values[1] * 1000).toFixed(0)}   Z ${(values[2] * 1000).toFixed(0)} mm`
      : "X —   Y —   Z — mm";
    const issues = [...presentations].map(([name, issue]) =>
      `${name}: ${issue.reports.map(report=>report.label).join(' / ')}`);
    const status = this.element.querySelector(".fk-status");
    status.textContent = issues.length
      ? issues.join(" · ") + (this.stale ? " · awaiting fresh status" : "")
      : this.stale
        ? "Pose / health status is stale"
        : "Drag to orbit · scroll to zoom";
    status.title = [...presentations].map(([name, issue])=>`${name}: ${issue.detail}`).join(' / ') || status.textContent;
  }
}
