# Station architecture

## Architecture decision records

### ADR 1 — Keep device control on the robot host

The dashboard, a USB leader and a policy can all supply targets. Giving each client direct access to the servo bus would let them issue competing writes. The Station worker serializes commands per arm and checks the current owner and operation before dispatch. This keeps the 100 Hz control loop local even when a client runs remotely. The trade-off is that a worker restart interrupts every client. Each must obtain fresh permission before it can resume control. See [operations and permission](runtime-reference.md#operations-and-permission).

### ADR 2 — Match camera frames separately from live previews

Waiting for all cameras before displaying any image would make every preview wait for the slowest camera. Each camera publishes independently. A separate ROS 2 node matches frames by source timestamp for clients that need a [complete set](web-api.md#continuous-camera-frame-sets). The matching step can discard frames or produce fewer sets than any individual stream. Clients that need the newest image from one view can read it directly.

### ADR 3 — Store telemetry locally before remote delivery

A network outage would leave a gap if the remote collector were the only place to store a sample. Station commits each scheduled sample to SQLite on the robot host. When configured, the uploader retries until the collector acknowledges durable storage. The collector identifies retries by device ID, runtime boot ID and sequence. This uses local disk space during an outage. Operators can check [storage and delivery](runtime-reference.md#telemetry-recording-and-releases) separately and reconcile late arrivals by the same keys.

## Runtime components

`lerobot_node` owns the single same-host worker process. Each arm has its own serialized device/control thread, state, permission, operation epoch and bounded model/IK worker. Each camera has one supervised capture/encoding process and immutable JPEG snapshots. Its latest metadata occupies one fixed-size shared slot; a blocked capture owner can be replaced only after it exits. ROS, policy and web consumers share that capture; no duplicate USB opens. The IPC socket has mode 0600 and device locks use canonical physical paths. Parent death terminates the hardware worker and its capture children; startup/recovery does not restore permission or old operations. See [camera mode validation and recovery](camera-recovery.md).

`workflow_manager` consumes shared observations, runs drift/availability rules and configured color-based fixed-cell sorting recipes, and invokes the same operation action. Sorting verification compares fresh destination and pickup evidence, not action completion. Recipes require measured poses and regions supplied in a deployment profile. Generic LLM/MCP helpers are optional future adapters, not control policies.

`telemetry_node` owns the SQLite journal, persistent schedule, incident/history services and background HTTPS upload. `dashboard_node` owns authenticated web controls and bridges remote source frames. `robot_state_publisher` runs per configured URDF with unique frame prefixes. `static_transform_publishers` publishes only supplied extrinsics. Optional `recorder` wraps an allowlisted MCAP recorder and saves configuration/model metadata.

IDL is under `ros2_ws/src/soarm_station_interfaces`. Messages use bounded resource IDs/strings and arrays for custom payloads; standard JointTrajectory is checked to 256 position-only points. Inline direct/model sequences are limited to 16 steps. Physical ROS interfaces use radians/metres. The gripper is explicitly percent until a physical joint mapping is provided. Unsupported constraints reject, rather than silently weakening a request.

Topic counts depend on the configured resources. The [runtime reference](runtime-reference.md) describes the public graph and control contracts. One Python ROS application package holds the thin adapters; substantial logic stays in independently testable `python/soarm_station` modules.

Control and feedback target 100 Hz, remote input 50–120 Hz, cameras 30 fresh FPS and ordinary dashboard rendering 10 Hz. Routine telemetry defaults to one sample per arm every 10 seconds (`monitoring.period_s`). Actual acquisition timestamps and measured rates remain distinct. No callback restamps an old physical sample to manufacture freshness. All command authority uses host CLOCK_BOOTTIME windows; remote timestamps are never compared to host monotonic clocks.

Native local/remote inference is outside final dispatch. Each result is admitted against the current operation and intent generation. A late result, mode switch, cancellation, lost input or camera dependency failure cannot restart an invalidated operation. Hold preserves support: no generic torque-off cleanup. The read-only adapter has a literal protocol READ allowlist and cannot emit a goal/torque/configuration/calibration write.
