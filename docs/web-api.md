# External application integration

The [README API tables](../README.md#web-api-tables) list every mounted application route, including aliases and the optional separate collector. This guide explains the control protocol. It describes the implemented gateway, not a generic ROS bridge: external programs need HTTPS/WSS access, but do not need to become ROS nodes or open robot devices.

Use an external LLM/MCP harness, CV pipeline or rule-based application to decide the task. Submit named joint targets, bounded Cartesian targets, joint paths or registered policy instructions. LeRobot is required on the execution/inference side for learned policies; an external agent sending ordinary joint/IK commands does not need a LeRobot policy.

## Connection, access and discovery

For HTTP actions, provide a unique `request_id` (1–64 letters, digits, `_`, `.`,
`:`, or `-`). POST `/api/operate` returns that same ID while ROS admission may
still be pending. GET `/api/operations/{id}` reports `done: false` and empty
feedback until real feedback arrives; receiving an ID does not mean the robot
has accepted or executed the command. Identical bodies/principals with the same
retained ID do not execute twice; conflicting reuse returns 409. The gateway
retains up to 256 recent request records, pruning completed records first.
Never reuse an ID or automatically replay a command after an uncertain response.

POST `/api/operations/{id}/cancel` with `{"operator_session_id":"..."}` cancels
only that request's ROS action. Cancellation before admission applies to its
late goal handle; it never issues an arm-wide Hold. `accepted: true` means the
scoped cancellation request was recorded, while `done` becomes true on an actual
result or definite rejection. Cancellation received before a matching POST records a bounded, principal-scoped
intent and returns `done: false`; a later matching POST is suppressed without
sending a ROS goal. Unmatched cancellation intents are never silently evicted;
when their bounded store is full, additional unknown cancellations return HTTP 503.
Uncertain outcomes remain explicit. The user-facing Hold button remains the explicit arm-wide action.

`GET /api/status` includes `readiness: {state, components}`. Each component has
`id`, `label`, `state`, `required` and `detail`; component states are `ready`,
`starting`, `waiting`, `fault` or `offline`. IDs are `controller:<arm>`,
`camera:<camera>`, `telemetry` and `input:<host>`. This describes monitoring
readiness, not permission to move. Input hosts are optional. Camera readiness
requires both native capture and recent source frames received by the dashboard.

`GET /api/history` returns `available` and `reason` alongside records/events.
Unavailable storage returns HTTP 503 with `available: false`; clients should
show that state and retry later, rather than interpreting it as an empty history.

The configured gateway normally listens on HTTPS port 8443. Trust the installation's CA/certificate. The default access middleware accepts actual loopback and Tailscale socket peers; otherwise supply `Authorization: Bearer <SOARM_STATION_TOKEN>`. `web.trusted_network_access: false` requires the bearer for those peers too. The token is separate from the client-generated `operator_session_id` used for motion ownership.

Browser mutations and WebSockets require a matching `Origin` when one is supplied. There is no permissive CORS proxy. An external server-side agent can connect directly; an embedded browser client should share the gateway origin. Use `soarm_station` as the camera/control WebSocket subprotocol. Headless WebSocket clients can use the bearer header; a browser requiring bearer access can supply `['soarm_station', token]`. Never put credentials in the URL. `/ws/input-host` is the separate native leader-registration protocol, not an ordinary joint-control socket.

This standard-library Python example is **read-only**. Set the URL and trust file for your installation; set the token only when required. It prints discovered resource IDs and current arm state without granting permission or sending a goal.

```python
import json
import os
import ssl
import urllib.request
import uuid

BASE = os.environ.get("STATION_URL", "https://localhost:8443").rstrip("/")
TLS = ssl.create_default_context(cafile=os.environ["STATION_CA"])
TOKEN = os.environ.get("SOARM_STATION_TOKEN", "")
OPERATOR = "external-" + uuid.uuid4().hex

def api(path, body=None, method=None):
    headers = {"Accept": "application/json"}
    if TOKEN:
        headers["Authorization"] = "Bearer " + TOKEN
    data = None
    if body is not None:
        headers["Content-Type"] = "application/json"
        data = json.dumps(body, allow_nan=False).encode()
    request = urllib.request.Request(BASE + path, data=data, headers=headers,
                                     method=method or ("POST" if data is not None else "GET"))
    with urllib.request.urlopen(request, context=TLS, timeout=10) as response:
        return json.load(response)

resources = api("/api/resources")
status = api("/api/status")
print("Arms:", [a["id"] for a in resources["arms"]])
print("Cameras:", [c["id"] for c in resources["cameras"]])
print("Arm state:", status["arms"])
```

Read joint names/limits, arm IDs and camera IDs from `/api/resources`. Status body joints are in `status['joints'][arm_id]` (`name` and `position` arrays), and the separate gripper value is `status['arms'][arm_id]['gripper_percent']`. ROS joint names may include the arm prefix; control payloads use the resource-local names listed by discovery. Use actual measured values and their freshness; missing observations are not zero-valued joints.

Units are radians for body joints, metres for Cartesian positions, XYZW for quaternions, seconds for HTTP durations, and calibrated percent for the separate gripper (0 closed / 100 open). MODEL outputs are adapted using the trained profile contract, not assumed to use those units directly.

## Continuous camera frame sets

`/soarm_station/camera_sync_node` subscribes to each configured camera's
`image_raw/compressed` topic. It continuously publishes **one package with
one original JPEG per camera** on `/soarm_station/camera/synchronized`
(`soarm_station_interfaces/msg/SynchronizedCameraFrames`, sensor-data QoS).
Matching runs as camera frames arrive, independently of web clients. Each
frame participates in at most one published package. If a camera falls behind,
the node discards frames that can no longer match.

An external client can fetch the latest complete package with
`GET /api/cameras/synchronized`. The gateway reads the most recent ROS
package it received. Two reads can return the same sequence. Use the pair
`(producer_id, sequence)` to recognize it across reads and node restarts.
For continuous delivery of packages, subscribe to the ROS topic. For the
fastest individual feed, subscribe to `/ws/camera/{camera_id}`.

```python
import base64

packet = api("/api/cameras/synchronized?max_age_ms=250")
print(packet["producer_id"], packet["sequence"], packet["span_ns"] / 1e6)
jpeg_by_camera = {
    frame["camera_id"]: base64.b64decode(frame["data_base64"])
    for frame in packet["frames"]
}
```

The node's `camera_sync.max_skew_ms` setting controls the maximum difference
between the earliest and latest camera stamp (default 25 ms). The package
`stamp_ns` is their midpoint and `span_ns` is their difference. Every
frame keeps its own `stamp_ns` and optical `frame_id`. Sequence numbers
and absolute nanosecond stamps are decimal strings in JSON. The capture
timestamps come from the Pi immediately after each camera read.

The optional HTTP query `max_age_ms` (integer 1–1000, default 250) bounds
the age of the **oldest** frame at the Pi. The response is HTTP 503 if no
fresh, complete set is cached. A new request can read the next set after more
frames arrive. For a combined camera and robot observation, use the per-arm
endpoint below.

## Time-matched observations

An external AI or controller can read `GET /api/arms/{arm_id}/observation`
to get one JPEG from each configured camera, the named measured joint
positions, and the arm status (including measured gripper opening) in one
response. Each camera keeps capturing at its own rate. For the newest view
from a single camera, use `/ws/camera/{camera_id}` or
`GET /api/cameras/{camera_id}.jpg`.

| Integer query parameter | Default | Range | Meaning |
|---|---:|---:|---|
| `max_skew_ms` | 25 | 0–100 | Maximum difference between the oldest and newest source stamps in one set. Zero requests an exact match. |
| `max_age_ms` | 250 | 1–1000 | Maximum age of the oldest sample, measured on the Pi. |
| `wait_ms` | 0 | 0–1000 | How long this request can wait for a qualifying set if none is available immediately. |

Using the authenticated `api()` helper above:

```python
import base64
from urllib.error import HTTPError

try:
    obs = api("/api/arms/arm1/observation?max_skew_ms=25&max_age_ms=250&wait_ms=300")
except HTTPError as error:
    if error.code != 503:
        raise
    print("No complete observation within the requested timing limits.")
else:
    images = {f["camera_id"]: base64.b64decode(f["data_base64"]) for f in obs["frames"]}
    joints = dict(zip(obs["joint_state"]["name"], obs["joint_state"]["position"]))
    print(obs["stamp_ns"], obs["span_ns"] / 1e6, joints, obs["arm_status"]["gripper_percent"])
```

`stamp_ns` and each frame's `stamp_ns` are decimal strings to preserve
nanosecond precision in JavaScript. `span_ns` is the measured spread in
nanoseconds. Each frame retains its optical `frame_id`; `joint_state` and
`arm_status` retain their original ROS headers. Two callers can receive the
same still-fresh set. A read does not consume frames. HTTP 503 indicates a
complete fresh set is unavailable; 400 indicates invalid parameters and 404
an unknown arm.

The camera stamp records when the Pi returned from the camera read. The
joint stamp records encoder sampling. The status header records publication,
and `arm_status.feedback_age_ms` describes the age of its motor feedback.
The timing bound applies to those stamps. Verifying simultaneous exposure
would require sensor timing measurements.

For ROS clients, each successful API read can publish the same observation
to `/soarm_station/arms/{arm_id}/observation` when there is a subscriber.
Subscribe with sensor-data QoS to `soarm_station_interfaces/msg/ObservationSnapshot`
to receive the original JPEG bytes in each frame's `image` field. The ordinary
camera topics and dashboard previews continue independently.

## Torque control

`POST /api/torque` changes motor holding torque independently of control permission:

```json
{"arm_id":"arm1","controller_session":"FROM_CURRENT_STATUS","enabled":false}
```

The response contains `success`, `measured_torque` (`ON`, `OFF`, `MIXED` or
`UNKNOWN`) and `message`. It forwards through
`/soarm_station/lerobot/set_torque` (`soarm_station_interfaces/srv/SetTorque`)
to the existing native motor owner. Read-only profiles reject torque writes.

Disabling revokes the current operation/permission before removing motor torque.
The arm is then free to move and must be physically supported. Enabling stages
freshly measured motor positions before applying torque; it does not grant
control permission or resume old inputs. Repeating an already-satisfied target
avoids motor writes. Replies require complete motor readback; unsuccessful or
unconfirmed changes must not be treated as a known physical state.

The existing permission/operation API remains separate. Intentionally starting
a new operation retains the adapter's existing staged startup behavior; an old
stream cannot resume after torque is disabled.

## Starting an operation

For a motion request, read current state, explicitly obtain permission, then send an operation with the same operator identity and current boot/controller IDs. The following functions extend the read-only helper above. **Calling them can operate the selected arm.** Use the mock configuration when first integrating a client.

```python
def enable_control(arm_id):
    state = api("/api/status")["arms"][arm_id]
    response = api("/api/permission", {
        "arm_id": arm_id,
        "controller_session": state["controller_session"],
        "operator_session_id": OPERATOR,
        "enable": True,
    })
    if not response["accepted"] or not response["permission"]:
        raise RuntimeError(response.get("reason", "Permission rejected"))
    return state

def start_operation(arm_id, operation):
    state = api("/api/status")["arms"][arm_id]
    body = dict(operation)
    body.update(arm_id=arm_id,
                runtime_boot_id=state["runtime_boot_id"],
                controller_session=state["controller_session"],
                operator_session_id=OPERATOR)
    return api("/api/operate", body)["request_id"]

def operation_status(request_id):
    return api("/api/operations/" + request_id)

def hold_arm(arm_id):
    result = api("/api/hold", {"arm_id": arm_id})
    if not result["success"]:
        raise RuntimeError(result.get("message", "Hold not confirmed"))
    return result
```

Call `enable_control(arm_id)` deliberately before starting. `start_operation` does not silently re-enable permission. Permission and operation identity are independent of API authentication. The owner admits one operation per arm; a competing operation can be rejected. A restart changes boot/controller identity; a reconnect does not continue the previous stream.

`request_id` is a gateway polling handle. `operation_status(request_id)` returns:

```json
{
  "done": false,
  "feedback": {
    "arm_id": "arm1",
    "phase": "READY",
    "operation_id": "NATIVE_OPERATION_ID",
    "runtime_boot_id": "BOOT_ID",
    "controller_session": "CONTROLLER_ID",
    "operation_epoch": 1,
    "stream_ready": true,
    "window_id": "HOST_WINDOW_ID",
    "window_valid_for_ms": 250,
    "last_accepted_input_id": "",
    "last_applied_input_id": "",
    "last_accepted_semantic_revision": 0,
    "last_sequence": 0
  },
  "result": null
}
```

For INLINE, feedback need not be stream-ready. Poll until `done: true`; inspect `result.execution_completed`, `result.result_code`, `result.reason` and `result.task_outcome`. HTTP acceptance is not physical completion, and execution completion does not establish task success. The gateway retains a bounded in-memory operation map, so this is not durable run history. A dashboard restart can lose polling handles.

For a DIRECT or TRAJECTORY timed path, both results below confirm dispatch of the final reference and retain the owner's motion permission. The gripper participates in the tolerance check when the path explicitly commands it.

| `result_code / reason` | Meaning |
| --- | --- |
| `COMPLETED / PATH_COMPLETE` | Fresh encoder readings were within the configured endpoint tolerances. |
| `COMPLETED / PATH_DISPATCHED_UNSETTLED` | The settling window elapsed with an encoder reading outside tolerance. The final reference remains applied. Read the measured joints, gripper and FK before choosing the next operation. |

In both cases `execution_completed` is true and `task_outcome` is `UNKNOWN`. An explicit operation deadline, lost feedback or a hardware fault still has its own terminal result.

Normal healthy INLINE completion retains the owner's permission. Explicit hold/disable ends that authority. An arm-ID-only Hold is arm-wide. An owner-scoped Hold checks the controller session, operator session and expected active operation together. A null expected operation identifies an idle grant. Do not blindly repeat an operation POST after a network timeout: reconcile current state first, because the earlier request may already have been admitted.

A successful explicitly scoped HTTP Hold may include a native `hold_receipt`. It identifies the arm, runtime boot, controller session, resulting operation epoch, prior operation ID, raw reason and confirmed sample sequence. A null prior operation ID denotes a hold of an idle grant. If that same grant retained a confirmed finite-operation result immediately before the Hold, the receipt also names its operation ID and terminal reason in `preceding_completion`. A matching later arm sample in the status or synchronized observation HTTP response includes `confirmed_scoped_hold`. It records the HTTP origin, scope and any supplied stop-reason hint. Missing evidence, a gateway restart, stale feedback, and a different boot, session, epoch, phase or reason leave the field absent.

This record describes the source of the hold. Physical stop clearance and any new motion permission are separate decisions. An operator can explicitly stop an idle arm. Retain the raw `fault` (including `SOURCE_STOP`), and honor existing stops, disconnects, faults and approval denials.

## Operation payloads

The `operation` argument to `start_operation` contains one of the shapes below; the helper adds arm/session/operator fields. `duration_s` at the top level is an optional operation limit, subject to configured bounds. STREAM has no default total lifetime limit unless the deployment sets `max_stream_duration_s`.

### DIRECT: named joints and gripper

```python
operation = {
    "operation_type": "DIRECT",
    "mode": "INLINE",
    "points": [
        {"time_s": 0.25, "positions": measured_positions, "gripper": measured_gripper},
        {"time_s": 1.5, "positions": planned_positions, "gripper": planned_gripper},
    ],
}
```

Here `measured_positions`/`planned_positions` are complete dictionaries of discovered body-joint names to radians, and gripper values are explicit percentages. DIRECT INLINE builds a checked timed path from the admitted reference and allows at most 16 steps. `time_s` is cumulative from operation start, positive and strictly increasing; the gateway derives each step duration. Specify the gripper even when unchanged—omitting it is not a documented preserve command. DIRECT STREAM also starts from the existing measured/held reference and uses the normal speed limits; its first target need not be pose-aligned.

For continuous input use `DIRECT` + `STREAM` with `/ws/control`, described below. This is also the entry point for an LLM agent that already generates joint targets.

### TRAJECTORY: timed joint positions

```python
operation = {
    "operation_type": "TRAJECTORY",
    "mode": "INLINE",
    "points": [
        {"time_s": 0.5, "positions": waypoint_one},
        {"time_s": 2.0, "positions": waypoint_two},
    ],
}
```

Provide 1–256 complete named joint points with increasing positive cumulative `time_s`. This HTTP path carries body position/time targets, not velocities, accelerations, effort or gripper changes. It preserves the current gripper reference; use DIRECT for explicit gripper commands. For HTTP TRAJECTORY STREAM, open a stream with no inline points and send `JOINT_TRAJECTORY` command bodies. A new semantic revision replaces the prior path from the admitted reference. This is path replacement, not a queued rolling-chunk planner.

### TRAJECTORY: Cartesian IK endpoints

```python
operation = {
    "operation_type": "TRAJECTORY",
    "mode": "INLINE",
    "payload_kind": "CARTESIAN_TARGET",
    "cartesian": [{
        "frame_id": discovered_base_frame,
        "position": target_xyz_metres,
        "orientation_mode": "POSITION_ONLY",
        "duration_s": 1.5,
    }],
}
```

Use 1–16 endpoints with `frame_id` exactly matching the configured arm base frame; this endpoint performs no automatic TF conversion. Each Cartesian `duration_s` is the duration of that segment, unlike cumulative joint `time_s`. `POSITION_ONLY` leaves orientation unconstrained; `STRICT_POSE` requires a normalized quaternion `orientation: [x,y,z,w]` and may be infeasible for this five-axis arm. The configured model, frame, IK residual and joint/path checks remain authoritative. The HTTP gateway rejects Cartesian STREAM. Its contract does not expose collision-clearance constraints or a continuous Cartesian-path guarantee; adding extra JSON fields does not enable them.

YOLO/CV detections must first be converted from pixels/depth into the declared robot frame using actual calibration. Alternatively, incremental teleoperation can call `/api/manual/{arm_id}/step`, then send its returned joint target through the existing DIRECT stream. Manual FK/step/preset/roll endpoints only calculate; receiving a successful calculation does not command the arm.

### Continuous manual Cartesian jogging

Check `GET /api/manual/{arm_id}/describe` for `native_jog`. On an owned persistent DIRECT WebSocket, use the normal fresh COMMAND envelope with `payload_kind: "MANUAL_JOG"` and this body:

```json
{"translation":[0.0,0.5,0.0],"elevation":0.0,"roll":0.0,"level":2,"position_only":false,"gripper_rate":0.0,"gripper_target":null}
```

Each component is normalized to −1…1. Profile 2 gives this example a requested +Y speed of 20 mm/s. Use a null jaw target and zero jaw rate to retain the admitted opening. Send all-zero rates on release. The Pi advances jog rates only through the packet's admitted window. The session can remain open at rest. A subsequent DIRECT joint command replaces the jog, while socket closure retires the owned operation. The FK and single-step HTTP routes remain calculation-only.

For the gamepad's automatic jaw lock, send an absolute `gripper_target` and a
nonzero uint32 `grasp_attempt`. Keep that ID for the current trigger pickup.
After contact, feedback repeats `frozen_grasp_attempt`, `grasp_freeze_reason`
and the held `jog_gripper_percent`. Apply the lock once for the matching
operation and pickup. Independent stick rates continue. While locked, send a
null jaw target and zero jaw rate. Use a new attempt ID when jaw following
resumes after explicit unlock and pickup, or after a release/full-squeeze
takeover. During trigger takeover the jaw holds until the return stroke can
open it from the held reference. Omitting the field or sending zero selects ordinary jog behavior.
ROS clients using these message types need the updated Station interfaces.

### MODEL: ACT or language-conditioned policy

For a managed profile, prepare its saved revision through `/api/v1/policy-profiles/{id}/prepare` and wait for its job. Select the intended arm's **matching ready profile revision** from `applied_by_arm` in `/api/v1/policy-runtime`; use its `runtime_profile_id` as the operation's `profile_id`. The saved human-readable profile ID and immutable runtime ID are different. Startup-configured policy IDs advertised for that arm by `/api/resources` can also be used directly; they do not require this management preparation flow.

```python
operation = {
    "operation_type": "MODEL",
    "mode": "INLINE",
    "profile_id": prepared_runtime_profile_id,
    "model_steps": [
        {"instruction": "Place the cup in the tray", "duration_s": 10.0},
    ],
}
```

INLINE supports 1–16 bounded model steps. For a policy with no language conditioning, such as a typical ACT checkpoint, supply an empty instruction and a bounded duration. A VLA instruction must match its trained capabilities; the GUI/descriptor does not make every policy language-conditioned. For continuously updated instructions use HTTP MODEL STREAM, `payload_kind: "MODEL_TASK"` and `body: {"instruction": "..."}`. Native descriptor text-generation support is not the same as action language conditioning.

## Continuous input and acknowledgments

### DIRECT control WebSocket

After permission, open `wss://HOST:8443/ws/control`. Its first JSON message is an operation envelope with `operation_type: "DIRECT"`, `mode: "STREAM"`, explicit arm/operator/boot/controller IDs and optional `duration_s`; do not put a point sequence into this opening message.

The opening message also accepts `input_semantics`:

| Value | Target lifetime |
| --- | --- |
| `persistent_target` | Browser/manual target intent remains accepted until replaced, stopped or canceled. Pauses in input or heartbeats do not expire the operation. The dashboard’s joint, keyboard and gamepad controls and the optional native reader use this mode. |
| `live_sample` (default) | Legacy/custom sampled-input clients must keep supplying fresh samples. Source/target expiry checks apply; Station teleoperation clients explicitly select `persistent_target`. |

This choice applies to DIRECT WebSocket operations only. An explicitly requested
operation duration still applies. Both modes retain permission checks, current
command windows, current-reference startup, rejection of old/out-of-order frames, and
operation-scoped cancellation on socket closure. A connection restart never
resumes a previous operation.

Before forwarding persistent commands, the gateway binds a dedicated local IPC
connection to that exact native operation. Connection closure, including a
gateway process exit, releases that operation by identity. This uses socket
lifetime rather than a heartbeat or inactivity deadline. A delayed status poll
does not disconnect an otherwise healthy manual-control socket.

Server text messages are:

- `{"type":"grant","grant":{...OperationFeedback...}}`: readiness, identity, current window and acceptance acknowledgments.
- `{"type":"state","state":{...},"joints":{...}}`: cached status and measured joints.
- `{"type":"input_rejected","reason":"..."}`: one invalid/obsolete sample was discarded; the established session remains open. Generate fresh input instead of replaying that frame.
- `{"type":"result","result":{...}}`: terminal result.
- `{"type":"error","reason":"..."}`: rejected or interrupted connection.

After `stream_ready` (including `PAUSED` grants), generate fresh targets using the current grant. A command frame is:

```json
{
  "arm_id": "arm1",
  "operator_session_id": "YOUR_STABLE_OPERATOR_ID",
  "runtime_boot_id": "FROM_GRANT",
  "controller_session": "FROM_GRANT",
  "operation_id": "FROM_GRANT",
  "operation_epoch": 1,
  "window_id": "FROM_CURRENT_GRANT",
  "sequence": 1,
  "frame_kind": "COMMAND",
  "payload_kind": "DIRECT_JOINT_TARGET",
  "input_id": "UNIQUE_INPUT_ID",
  "body": {"positions": {"joint_name": 0.1}, "gripper": 35.0, "gripper_unit": "percent"}
}
```

Replace the illustrative one-joint dictionary with the entire discovered body-joint set. Copy `operation_epoch` and all identities from actual feedback; example values are not defaults. The first complete target may differ from the current pose; the controller converges with velocity slew; there is no software angle or measured-lead clamp. Increase `sequence` for every transmitted frame, not just target changes. Track `last_accepted_input_id` and `last_applied_input_id`; source validity and actual dispatch are distinct.

The host supplies approximately 250-ms windows. Track their usable lifetime against your own local elapsed time, accounting for response delay; never compare monotonic clocks between hosts or re-stamp a cached sensor sample as fresh. The current native operator requests 50–120 Hz input, while the device dispatch loop remains approximately 100 Hz. Keep latest targets rather than queuing stale poses across latency/reconnect.

`HEARTBEAT` and `END` frames carry the same current identities/window/sequence with `payload_kind: "NONE"` and no command body. For `live_sample`, heartbeats maintain source liveness but do not extend a stale target's lifetime. For `persistent_target`, target intent does not need periodic renewal. END or control-socket loss ends that operation and revokes its permission. Reconnection requires an explicit new operation from the current reference; it never resumes old commands.

### MODEL and TRAJECTORY over HTTP STREAM

1. Start `/api/operate` with the corresponding type and `mode: "STREAM"`, with no inline points/model steps. MODEL requires a registered `profile_id`; omit that field for TRAJECTORY.
2. Poll `/api/operations/{request_id}` for `feedback.stream_ready` and a usable window. The dashboard client polls this at about 50 ms; this does not set the native motor rate.
3. POST frames to `/api/stream` with the same envelope as above and `operator_session_id`. Use `MODEL_TASK` + `{instruction}` or `JOINT_TRAJECTORY` + `{points}`.
4. For every new semantic command, supply a positive increasing `semantic_revision`. Retrying the current intent preserves its revision, `input_id` and body while using a new transport sequence and current window. Retired revisions cannot be replayed.
5. Check feedback `last_accepted_input_id` / `last_accepted_semantic_revision` before treating an update as accepted. Continue current-window HEARTBEAT frames while a sparse instruction/path remains active, even when its content has not changed. The bundled client uses approximately 100-ms heartbeats.
6. A STREAM trajectory keeps its final reference and accepts replacements. `feedback.reason = PATH_DISPATCHED_UNSETTLED` reports an endpoint outside tolerance after the settling window. It clears on convergence or an accepted replacement. Continue heartbeats and use the acknowledged revision and input ID to track acceptance. Send END or deliberately hold the arm to finish.

`/api/stream` returning `{"forwarded":true}` is not an acceptance receipt. `/ws/control` rejects MODEL and TRAJECTORY opening goals; do not send those modes there. An external instruction generator can run at its own semantic cadence while its transport maintains the active source.

## Reuse the browser transport

For a same-origin browser integration, the existing ES module handles identity, windows, acceptance checks, latest targets and camera URLs:

```javascript
import { StationClient } from "/assets/transport.js";

const client = new StationClient({ onState: console.log, onOperation: console.log });
await client.connect(); // Optional token argument for bearer-only access.
// The following are explicit user/application actions, not startup behavior:
// await client.enable("arm1");
// await client.startManual("arm1");
// client.setManualTarget({ positions: completeJointMap, gripper: 35, gripper_unit: "percent" });
// await client.submit("arm1", "MODEL", "STREAM", { instruction: "..." }, runtimeProfileId);
// await client.updateStream({ instruction: "..." });
// await client.endOperation();
// await client.hold("arm1");
```

`startManual` seeds its initial target from measured state. Its returned promise means the transport opened, not that every target is already admitted; use operation events. This module is the dashboard client, not a separately versioned npm SDK. Native Python leader/JSON clients can inspect `python/soarm_station/operator.py`; that legacy CLI still requires `--ca` and `SOARM_STATION_TOKEN` in its environment even on trusted networks. The browser USB flow and optional server-side input hosts use the same gateway access policy. [Leader setup](leader-input.md)

## Browser camera video over UDP

Create an `RTCPeerConnection` with `iceServers: []` and add one video
transceiver with `direction: "recvonly"`. Set the local offer, wait for ICE
gathering to complete, and post the gathered SDP to
`/api/cameras/{camera_id}/webrtc` using the same HTTPS access as the other
camera routes.

```json
{"type":"offer","sdp":"<gathered SDP>","resolution":"320x240"}
```

Apply the returned `{"type":"answer","sdp":"..."}` as the remote description.
Attach the received track to a muted, inline-playing video element. The four
preview resolutions match the dashboard menu. An omitted resolution uses
the source dimensions. The server sends video via DTLS-SRTP over ICE/UDP
from its existing camera cache. Closing the peer releases the preview
session. Existing single-camera JPEG, WSS and synchronized frame-set
endpoints retain their separate delivery contracts.

## Cameras, graph and errors

`GET /api/cameras/{id}.jpg` returns the cached JPEG with `X-Source-Time-Ns` and no-store caching. `/ws/camera/{id}` emits binary JPEG messages only, with no per-frame JSON timestamp envelope and no application-level command input. Its send loop is capped at 30 Hz, but actual frames follow measured capture rate. Reuse these streams for CV/dashboard viewing instead of opening the USB camera a second time.

ROS graph discovery is metadata, not a command proxy. Continuous graph-wide monitoring uses renewable leases through `/api/v1/ros/watch`; eligible topic and action-response counters are bounded and do not expose arbitrary payloads. The separate finite-sample API still observes at most two topics for up to ten seconds. Neither interface publishes commands into topics. See [the watch contract](dashboard-api.md#continuous-live-watch). `/api/workflows` runs a registered startup recipe; the current built-in executor is a configured color-sort workflow, not a general uploaded Python/LLM pipeline. External workflows can orchestrate the operation API directly.

Check HTTP status and response content type. Policy-management errors are structured JSON (`schema_version`, `code`, `message`, optional `details`); older dashboard routes can return plain-text 400/401/403 errors. A successful HTTP response can still contain `accepted:false`, a failed job, or an operation result with `execution_completed:false`. Preserve edits on 409 revision conflicts and inspect per-job errors before applying/running a model. See [model upload](model-weight-upload.md) and [policy-management schemas](policy-management-api.md).


### Continuous leader takeover and scoped handoff

Browser USB leaders use an explicitly owned DIRECT stream on `/ws/control`
with `input_semantics: "live_sample"` and `source: "browser_leader"`. `GET
/api/leader-profiles` supplies calibration and motor mapping. `POST
/api/leader-profiles` imports a profile on Station. The browser reads after
each valid window and discards late USB replies. A new Follow command is
required after Freeze or disconnect. [Browser leader guide](leader-input.md)

For a **Station input** source, the dashboard uses the existing
`POST /api/input-hosts/{host_id}/start` route with `pickup:false`.

For clients deliberately needing the old manual pickup behavior, explicit
`pickup:true` remains an opt-in: it waits for the raw leader pose to match the
native held reference. The dashboard does not request that mode.

`POST /api/hold` optionally accepts all three ownership fields:
`controller_session`, `operator_session_id`, and `operation_id` (null for an
idle permission grant). This conditional form holds only that exact owner and
operation. Incomplete scopes reject; a changed owner returns `success: false`.
The original `{ "arm_id": "arm1" }` form remains the explicit operator Hold.

Leader and command-line DIRECT teleoperation use `persistent_target`. Packet
windows reject stale inputs without expiring the operation; control/feedback
gaps pause dispatch. Explicit duration requests, Stop, genuine hardware faults
and control-connection closure retain their defined effects.
