# Control dashboard

The Control tab selects Joint targets, IK keyboard jog or Leader arm from one dropdown.
The shared lower panel renders the configured URDF as a projected skeleton on
white: black measured joints/links, gray dashed target, red specifically reported
motor fault/stall. Drag orbits; wheel zooms; Reset restores the view. The schematic
is FK, not a collision model. Unknown/stale telemetry never invents or clears an
issue. The marker returns to black only after current following/reference and
health evidence clears that kind of issue. Generic errors remain generic.

Controls keep the station font, aligned rectangular actions and compact rounded
range sliders. Decorative panel/page indices are removed. On short desktop
screens the page can scroll instead of crushing the pose view; the upper control
area scrolls independently while the action row and FK remain separate.

Keyboard IK uses J/K for X+/−, L/H for Y−/+, F/D for Z−/+, I/U elevation−/+,
G/S roll−/+, [/] close/open. Levels 1–5 select speed, Shift temporarily selects
maximum. Tab selects position-only. R/T/E select reference−90°/reference/+90°.
The November 15 mapping revision swaps only J and K; the control-frame rotation,
speed levels and all other keys retain their previous behavior.
N requests the configured Home in every manual mode, Space preserves the wrist
at Home, M requests configured Fold, and Esc stops. Keys do not operate while
editing an input/select/text field. Releasing keys, blur or hiding the panel
ends held jog intent. Mode changes stop the old producer. The existing DIRECT
stream retains single motor ownership, windows, current-reference startup and normal limiting.
No game controller is included in this revision.

Home preserves the admitted gripper reference when available, including under
contact. The explicit optional configuration is installed with
`scripts/configure-manual-home.py --config PATH --arm ID`. Its November 15
orientation revision keeps the historical shoulder/elbow targets [0, −50, 65]
degrees and sets wrist flex to −14.999627° and wrist roll to −87.210718°.
In the configured SO-101 URDF, the full Home TCP frame's +Y then aligns with
base +Z and points vertically upward in the default FK view. Roll alone would
leave about 15° of tilt. The modeled TCP moves about 49.8 mm from the historical
Home; this is a changed preset, not an in-place orientation adjustment.

The separate `wrist_roll_reference_rad` stays at zero, so R/T/E remain −90°/0°/+90°.
Making the new Home roll the reference would put R at −177.21°, beyond the
configured roll limit. Operator yaw and speed settings are unchanged. Partial
Home still preserves the current roll, so its +Y direction is not guaranteed
vertical. These are device-free FK checks, not a new physical motion validation.
Fold uses the previously observed five-joint target from August 5, with jaw
preservation. The user approved a shoulder minimum of −105° on November 15 so
the recorded −104.7912° Fold fits; the profile and URDF share that lower bound.
Neither preset is an all-zero fallback, and importing Fold does not execute it.

Pure FK/IK/preset routes are `/api/manual/{arm}/describe` (GET) and
`/fk`, `/step`, `/preset`, `/roll` (POST). They calculate only. Motion still
uses the existing DIRECT websocket. Only one solve is pending per panel; old
results cannot restart control after Stop, mode changes or disconnection.
See [calculator contracts](manual-control-backend.md) and [browser USB leader](leader-input.md).

The Leader panel pairs the operator computer’s USB serial adapter through the
browser. It verifies the selected calibration before motion. An optional
Station-attached input source can be selected in the same panel. Freeze, Home
and mode changes retire the owned run. [Browser leader guide](leader-input.md)

## Telemetry collector

Storage and queue counters are omitted from the dashboard. Routine samples
default to every 10 seconds, with 30-day
retention and a 512-MiB budget. It is a disk-backed history, not a RAM queue.
The status API retains local storage and configured-collector acknowledgment
metadata. The course guide page 1 requires
wireless upload plus live/history dashboard and unattended 72-hour recovery;
page 4 section 5.4 calls for expected/received messages and explanations of gaps.
The exact large counter is a UI choice, not a rubric item.

A read-only audit found 50,342 local rows, 128 acknowledged and 50,214 queued,
with no collector endpoint configured. The 128 acknowledgments were the earlier
loopback HTTPS test, not proof of an off-device wireless deployment. Collector
and outbox software exist; choosing/deploying an external collector and the
72-hour measured run remain distinct work. Local-only mode reports no upload
queue and does not claim those records were remotely acknowledged.

Leader **Gripper follow / O** can freeze the last sent gripper reference while
body poses continue. Re-enabling uses fresh calibrated leader samples; this
setting neither grants permission nor renews input liveness. The FK overlay in
Leader mode is labeled Leader and uses the host's observed pose, never the
Joint-mode draft. IK readouts show measured TCP/elevation/roll/jaw values next
to the corresponding jog buttons.

### Display-only tracking indicators

The native snapshot now exposes the controller's existing per-joint no-progress
ages. An ACTIVE, fresh, lead-limited body joint with admitted-reference error
above its normal tolerance and at least 1 s without measured progress is shown red
as `TRACKING_NOT_PROGRESSING`. `manual_control.stall_indicator_s` may tune the
indicator threshold. The controller's existing outside-envelope tracking state
also appears red for the affected body joint. These diagnostics do not add a
stall-stop deadline, throttle input or change motor limits. Ordinary lead
limiting and normal gripper contact are not labeled as stalls. Recovery still
requires fresh following feedback within tolerance; stale data cannot clear it.
The FK view requests fresh geometry up to 20 Hz, independently of 100 Hz control.

### End-effector axes — November 13, 2026

The FK renderer includes the wrist-to-TCP segment (restored at the operator's
request) and draws X/Y/Z at the actual measured TCP, oriented by the columns of
its FK rotation matrix.
The base grid remains the only grid. The gripper hinge, joint fault markers,
TCP calibration, kinematics and control are unchanged. Both frame indicators
are included in the view fit so their labels remain visible while orbiting.

### Visible gripper fingers — November 13, 2026

The view now draws the fixed finger to the TCP and the hinged moving finger,
using the older controller's SO-101 schematic geometry. Measured gripper
percentage animates the black finger; target/leader percentage drives the
gray overlay. The hinge keeps its existing fault color, and the EE axes remain.
The normalized percentage maps to the URDF jaw limits with a representative
65 mm finger length; this is an opening illustration, not calibrated aperture
metrology. Only the dashboard's device-free FK calculation and rendering changed.

### Camera handedness correction — November 13, 2026

The old screen basis and painter depth used opposite handedness. With positive
pitch it looked like an underside view even though depth ordering assumed the
other side. The viewer now uses a consistent right-handed right/up/back basis,
with positive pitch above the table and depth including height. The FK, joint
values, jaw-angle mapping and motor signs were not changed.

Independent Pinocchio comparisons matched the jaw FK to numerical precision.
Projection tests cover orthonormality, right×up=back, above-table elevation and
depth ordering. At the inspected arm pose, the 0→100% opening projects rightward
instead of leftward. This is a browser-only correction; no service reload or
physical movement is needed.

## Diagnose a control owner disconnect

The Pi dashboard writes a `Control stream closed` journal entry for each
admitted control WebSocket. Inspect it near the reported hold time:

```bash
journalctl --user -u soarm-station.service --since '15 minutes ago' | grep -E 'Control (hold|stream closed)'
```

`peer_close` records a WebSocket close frame. A supported, browser-reported
reason such as `tab_hidden`, `control_hidden` or `page_exit` identifies the
client action when its message arrives. `socket_eof` and `transport_error`
can occur without a close frame and cannot identify what interrupted the link.
Look for a matching `Control hold` record when a scoped Hold reached the Pi
before the socket closed. The operation ID and last forwarded sequence can be
compared with the native owner's hold context. The last reported accepted
sequence is sampled feedback and may lag the most recent input.
