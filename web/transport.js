/** Authenticated browser transport for the existing SO-Arm Station gateway.
 * No permission grant, operation reconnect, or command replay is automatic.
 * Positions are radians; gripper targets are explicit calibrated percentages.
 */

export class StationError extends Error {
  constructor(message, code = "TRANSPORT_ERROR", status = 0) {
    super(message);
    this.name = "StationError";
    this.code = code;
    this.status = status;
  }
}
export function isTransientTransportError(error) {
  if(['TIMEOUT','NETWORK_ERROR'].includes(error?.code))return true;
  if(error?.code==='HTTP_ERROR')return error.status===408 || error.status===429 || error.status>=500;
  return false;
}

const clone = (value) => JSON.parse(JSON.stringify(value));
const finite = (value, label) => {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    throw new StationError(`${label} must be finite`, "INVALID_INPUT");
  }
  return value;
};
const noop = () => {};
const UNSETTLED_ENDPOINT = "PATH_DISPATCHED_UNSETTLED";
const endpointWarning = "Final target sent. Measured position is outside tolerance.";
const allowedKeys = (value, keys, label = "Payload") => {
  if (!value || typeof value !== "object" || Array.isArray(value))
    throw new StationError(`${label} must be an object`, "INVALID_INPUT");
  for (const key of Object.keys(value))
    if (!keys.includes(key))
      throw new StationError(
        `${label} does not support field ${key}`,
        "INVALID_INPUT",
      );
};
const deferred = () => {
  let resolve, reject;
  const promise = new Promise((yes, no) => {
    resolve = yes;
    reject = no;
  });
  return { promise, resolve, reject };
};

function gatheredIce(peer, signal) {
  return new Promise((resolve, reject) => {
    const check = () => {
      if (!signal.aborted && peer.iceGatheringState !== "complete") return;
      peer.removeEventListener("icegatheringstatechange", check);
      signal.removeEventListener("abort", check);
      if (signal.aborted) reject(new StationError("Camera closed", "CANCELED"));
      else resolve();
    };
    peer.addEventListener("icegatheringstatechange", check);
    signal.addEventListener("abort", check);
    check();
  });
}

function udpCandidatesOnly(sdp) {
  const lines = sdp.split(/\r?\n/);
  const udp = /^a=candidate:\S+\s+\d+\s+udp\s/i;
  if (!lines.some(line => udp.test(line)))
    throw new StationError("No UDP camera address available", "UDP_UNAVAILABLE");
  return lines.filter(line => !line.startsWith("a=candidate:") || udp.test(line)).join("\r\n");
}

export class StationClient {
  #token = "";

  constructor({
    onState = noop,
    onConnection = noop,
    onOperation = noop,
    onError = noop,
    onCamera = noop,
    env = {},
    pollMs = 100,
    operationPollMs = 50,
    manualHz = 100,
    heartbeatMs = 100,
    requestTimeoutMs = 5000,
    graphRequestTimeoutMs = 15000,
    ackTimeoutMs = 2000,
  } = {}) {
    const g = globalThis;
    this.env = {
      fetch: (...args) => g.fetch(...args),
      WebSocket: g.WebSocket,
      RTCPeerConnection: g.RTCPeerConnection,
      MediaStream: g.MediaStream,
      setTimeout: (...args) => g.setTimeout(...args),
      clearTimeout: (id) => g.clearTimeout(id),
      now: () => g.performance.now(),
      uuid: () => g.crypto.randomUUID(),
      origin: g.location?.origin || "https://station.invalid",
      createObjectURL: (blob) => g.URL.createObjectURL(blob),
      revokeObjectURL: (url) => g.URL.revokeObjectURL(url),
      afterPaint: (callback) =>
        g.requestAnimationFrame
          ? g.requestAnimationFrame(callback)
          : g.setTimeout(callback, 0),
      decodeImage: async (url) => {
        if (!g.Image) return;
        const image = new g.Image();
        image.src = url;
        await image.decode();
      },
      ...env,
    };
    this.callbacks = { onState, onConnection, onOperation, onError, onCamera };
    this.timing = {
      pollMs,
      operationPollMs,
      heartbeatMs,
      requestTimeoutMs,
      graphRequestTimeoutMs,
      ackTimeoutMs,
      manualMs: 1000 / manualHz,
    };
    if (!Number.isFinite(manualHz) || manualHz < 1 || manualHz > 120) {
      throw new StationError("manualHz must be within 1–120", "INVALID_INPUT");
    }
    this.state = {};
    this.connected = false;
    this.operatorSessionId = `browser-${this.env.uuid()}`;
    this._generation = 0;
    this._active = null;
    this._statusPromise = null;
    this._statusTimer = null;
    this._stateEmitTimer = null;
    this._lastStateEmit = -Infinity;
    this._requests = new Set();
    this._ownedArms = new Set();
    this._ownedGrants = new Map();
    this._cameras = new Map();
  }

  get currentOperation() {
    return this._active ? this._publicOperation(this._active) : null;
  }
  get operation() {
    return this.currentOperation;
  }

  _emit(name, value) {
    try {
      this.callbacks[name](value);
    } catch (error) {
      if (name !== "onError") this._error(error);
    }
  }
  _error(error) {
    this._emit(
      "onError",
      error instanceof Error ? error : new StationError(String(error)),
    );
  }
  _connection(state, reason = "") {
    this._emit("onConnection", {
      state,
      reason,
      connected: this.connected,
      controlSocketOpen: this._active?.transport === "websocket" && this._active.ws?.readyState === 1,
    });
  }
  _publicOperation(op) {
    return {
      localId: op.localId || null,
      state: op.state,
      type: op.type,
      mode: op.mode,
      armId: op.armId,
      requestId: op.requestId || null,
      operationId: op.operationId || null,
      ready:
        Boolean(op.grant) &&
        this.env.now() < op.grant.localDeadline &&
        !op.ending,
      transport: op.transport,
      socketOpen: op.transport === "websocket" && op.ws?.readyState === 1,
      lastAcceptedRevision: op.acceptedRevision,
      lastAcceptedInputId: op.acceptedInputId || "",
      pendingInputId: op.pending?.inputId || null,
    };
  }
  _operationEvent(op, event, extra = {}) {
    this._emit("onOperation", {
      ...this._publicOperation(op),
      event,
      detail: "",
      result: null,
      ...extra,
    });
  }
  _requireConnected() {
    if (!this.connected)
      throw new StationError(
        "Connect before using the station",
        "DISCONNECTED",
      );
  }
  _arm(armId) {
    if (
      typeof armId !== "string" ||
      !armId ||
      !Object.hasOwn(this.state.arms || {}, armId)
    ) {
      throw new StationError("Select a known arm explicitly", "UNKNOWN_ARM");
    }
    const arm = this.state.arms[armId];
    if (!arm.runtime_boot_id || !arm.controller_session) {
      throw new StationError("Waiting for arm session identity", "NOT_READY");
    }
    return arm;
  }
  _url(path, websocket = false) {
    if (
      typeof path !== "string" ||
      !path.startsWith(websocket ? "/ws/" : "/api/") ||
      path.includes("\\")
    ) {
      throw new StationError(
        "Only station-relative API paths are allowed",
        "INVALID_PATH",
      );
    }
    const base = new URL(this.env.origin);
    const url = new URL(path, base);
    if (url.origin !== base.origin)
      throw new StationError(
        "Cross-origin requests are not allowed",
        "INVALID_PATH",
      );
    if (websocket) url.protocol = base.protocol === "https:" ? "wss:" : "ws:";
    return url.href;
  }

  async _request(path, body, token = this.#token, signal) {
    const url = this._url(path);
    const encoded = body === undefined ? undefined : JSON.stringify(body);
    if (encoded && new TextEncoder().encode(encoded).length > 262144) {
      throw new StationError(
        "Request exceeds the gateway size limit",
        "INVALID_INPUT",
      );
    }
    const controller = new AbortController();
    const abort = () => controller.abort();
    if (signal?.aborted) abort();
    else signal?.addEventListener("abort", abort, { once:true });
    const entry = { controller, readOnly: body === undefined };
    this._requests.add(entry);
    let timedOut = false;
    const timer = this.env.setTimeout(() => {
      timedOut = true;
      controller.abort();
    }, body === undefined && ["/api/v1/ros/graph", "/api/graph"].includes(path)
      ? this.timing.graphRequestTimeoutMs : this.timing.requestTimeoutMs);
    try {
      const response = await this.env.fetch(url, {
        method: body === undefined ? "GET" : "POST",
        headers: {
          ...(token ? { Authorization: `Bearer ${token}` } : {}),
          Accept: "application/json",
          ...(body === undefined ? {} : { "Content-Type": "application/json" }),
        },
        body: encoded,
        signal: controller.signal,
        cache: "no-store",
        redirect: "error",
        credentials: "same-origin",
        keepalive: path === '/api/hold' || /^\/api\/operations\/[^/]+\/cancel$/.test(path),
      });
      if (!response.ok) {
        const raw = await response.text();
        const detail = (
          token ? raw.replaceAll(token, "[redacted]") : raw
        ).slice(0, 512);
        throw new StationError(
          detail || `HTTP ${response.status}`,
          response.status === 401 || response.status === 403
            ? "AUTH_REQUIRED"
            : "HTTP_ERROR",
          response.status,
        );
      }
      return await response.json();
    } catch (error) {
      if (timedOut)
        throw new StationError("Station request timed out", "TIMEOUT");
      if(!(error instanceof StationError) && error?.name!=='SyntaxError')
        throw new StationError(error?.name==='AbortError'?'Station request canceled':'Station connection interrupted',
          error?.name==='AbortError'?'CANCELED':'NETWORK_ERROR');
      throw error;
    } finally {
      this.env.clearTimeout(timer);
      this._requests.delete(entry);
      signal?.removeEventListener("abort", abort);
    }
  }
  request(path, body) {
    this._requireConnected();
    return this._request(path, body);
  }

  async connect(token = "") {
    if (
      typeof token !== "string" ||
      (token !== "" && (token.trim().length < 24 || /[\s,]/.test(token.trim())))
    ) {
      throw new StationError(
        "Enter the configured operator token",
        "INVALID_TOKEN",
      );
    }
    if (this.connected || this.#token || this._active || this._cameras.size)
      await this.disconnect();
    const generation = ++this._generation;
    this.#token = token.trim();
    this.operatorSessionId = `browser-${this.env.uuid()}`;
    this._connection("connecting");
    try {
      const state = await this._request("/api/status");
      if (generation !== this._generation)
        throw new StationError("Connection canceled", "CANCELED");
      this.connected = true;
      this._applyState(state);
      this._connection("connected");
      this._scheduleStatus();
      return state;
    } catch (error) {
      if (generation === this._generation) {
        this.#token = "";
        this.connected = false;
        this._connection("disconnected", error.message);
      }
      throw error;
    }
  }
  async disconnect(closeReason = "client_disconnect") {
    const token = this.#token;
    const active=this._active,grants=new Map(this._ownedGrants);
    if(active)grants.set(active.armId,{arm_id:active.armId,controller_session:active.session,
      operator_session_id:active.principal,operation_id:null});
    ++this._generation;
    this.connected = false;
    this.#token = "";
    this.env.clearTimeout(this._statusTimer);
    this._statusTimer = null;
    this.env.clearTimeout(this._stateEmitTimer);
    this._stateEmitTimer = null;
    for (const entry of this._requests)
      if (entry.readOnly) entry.controller.abort();
    this._stopLocalOperation("disconnected", "Connection closed", closeReason === "page_exit" ? closeReason : "client_disconnect");
    for (const id of [...this._cameras.keys()]) this.closeCamera(id);
    this._ownedArms.clear();
    this._ownedGrants.clear();
    this._connection("disconnected");
    if(active?.transport==='http')await this._cancelHttpOperation(active,token);
    if (grants.size) {
      const results = await Promise.allSettled(
        [...grants.values()].map(scope =>
          this._request("/api/hold", scope, token),
        ),
      );
      for (const result of results)
        if (result.status === "rejected")
          this._error(
            new StationError(
              "Disconnected; owned idle permission cleanup could not be confirmed",
              "HOLD_UNCONFIRMED",
            ),
          );
    }
  }
  _scheduleStatus() {
    if (!this.connected || this._statusTimer !== null) return;
    this._statusTimer = this.env.setTimeout(async () => {
      this._statusTimer = null;
      try {
        await this.refresh();
      } catch (error) {
        if (this.connected) {
          this._connection("degraded", error.message);
          if (error.code === "AUTH_REQUIRED") {
            this._error(error);
            await this.disconnect();
          }
        }
      } finally {
        this._scheduleStatus();
      }
    }, this.timing.pollMs);
  }
  refresh() {
    this._requireConnected();
    if (this._statusPromise) return this._statusPromise;
    const generation = this._generation;
    const promise = this._request("/api/status")
      .then((state) => {
        if (generation === this._generation && this.connected) {
          this._applyState(state);
          this._connection("connected");
        }
        return state;
      })
      .finally(() => {
        if (this._statusPromise === promise) this._statusPromise = null;
      });
    this._statusPromise = promise;
    return promise;
  }
  _applyState(state) {
    this.state = state;
    for (const [id,scope] of this._ownedGrants) {
      const current=state.arms?.[id];
      if(current?.permission===false || (current?.controller_session && current.controller_session!==scope.controller_session)) {
        this._ownedArms.delete(id);this._ownedGrants.delete(id);
      }
    }
    const op = this._active;
    const arm = op && state.arms?.[op.armId];
    if (
      arm &&
      (arm.runtime_boot_id !== op.boot || arm.controller_session !== op.session)
    ) {
      this._ownedArms.delete(op.armId);
      this._ownedGrants.delete(op.armId);
      this._stopLocalOperation(
        "interrupted",
        "Runtime/session changed; start a new operation explicitly",
      );
    }
    this._notifyState();
  }
  _notifyState(immediate = false) {
    const wait = this.timing.pollMs - (this.env.now() - this._lastStateEmit);
    if (immediate || wait <= 0) {
      this.env.clearTimeout(this._stateEmitTimer);
      this._stateEmitTimer = null;
      this._lastStateEmit = this.env.now();
      this._emit("onState", this.state);
    } else if (this._stateEmitTimer === null) {
      this._stateEmitTimer = this.env.setTimeout(() => {
        this._stateEmitTimer = null;
        if (this.connected) this._notifyState(true);
      }, wait);
    }
  }

  async enable(armId) {
    this._requireConnected();
    const arm = this._arm(armId),
      token = this.#token,
      generation = this._generation;
    const boot=arm.runtime_boot_id,scope=Object.freeze({arm_id:armId,controller_session:arm.controller_session,
      operator_session_id:this.operatorSessionId,operation_id:null});
    const result = await this._request("/api/permission", {
      arm_id: armId,
      controller_session: scope.controller_session,
      operator_session_id: scope.operator_session_id,
      enable: true,
    });
    if (generation !== this._generation || this.operatorSessionId!==scope.operator_session_id ||
      this.state.arms?.[armId]?.controller_session!==scope.controller_session ||
      this.state.arms?.[armId]?.runtime_boot_id!==boot) {
      // A rejected grant acquired nothing; do not stop another controller.
      if (result.accepted)
        await this._request("/api/hold", scope, token).catch(
          () => this._error(new StationError('Late owned idle permission cleanup could not be confirmed','HOLD_UNCONFIRMED')),
        );
      throw new StationError(
        "Permission response belongs to a closed connection",
        "CANCELED",
      );
    }
    if (!result.accepted)
      throw new StationError(
        result.reason || "Control permission rejected",
        "PERMISSION_REJECTED",
      );
    this._ownedArms.add(armId);
    this._ownedGrants.set(armId,scope);
    this.state.arms[armId] = { ...this.state.arms[armId], permission: Boolean(result.permission) };
    this._notifyState(true);
    return result;
  }
  ownsPermission(armId) {
    const scope=this._ownedGrants.get(armId),arm=this.state.arms?.[armId];
    return Boolean(this.connected && this._ownedArms.has(armId) && scope && arm?.permission===true &&
      scope.controller_session===arm.controller_session && scope.operator_session_id===this.operatorSessionId);
  }
  async releaseIdlePermission(armId,scope) {
    this._requireConnected();
    const captured=this._ownedGrants.get(armId),generation=this._generation;
    const body={arm_id:armId,controller_session:scope.controller_session,
      operator_session_id:scope.operator_session_id,operation_id:null};
    const result=await this._request('/api/hold',body);
    if(result.success && generation===this._generation && this._ownedGrants.get(armId)===captured &&
      this._active?.armId!==armId && this.operatorSessionId===body.operator_session_id &&
      this.state.arms?.[armId]?.controller_session===body.controller_session) {
      this._ownedArms.delete(armId);this._ownedGrants.delete(armId);
      this.state.arms[armId].permission=false;this._notifyState(true);
    }
    return result;
  }
  async retireOperation(localId, cause) {
    const operation=this._active,token=this.#token;
    if(!localId || operation?.localId!==localId)return false;
    const closeReason = ['tab_hidden','control_hidden','page_exit','browser_leader_stop'].includes(cause)
      ? cause : 'operation_retired';
    this._stopLocalOperation('stopping','Retiring the canceled local operation',closeReason);
    if(operation.transport==='http')return this._cancelHttpOperation(operation,token);
    return true;
  }
  async hold(armId, scope = null, cause = 'operator_hold') {
    this._requireConnected();
    this._arm(armId);
    // Stop producing targets now, but keep the owned connection alive until
    // conditional Hold is acknowledged. Closing it first lets EOF revoke the
    // owner before the scoped request arrives, falsely rejecting the handoff.
    const candidate = this._active?.armId === armId ? this._active : null;
    const retiring = candidate && (!scope || (
      candidate.operationId === scope.operation_id &&
      candidate.session === scope.controller_session &&
      candidate.principal === scope.operator_session_id)) ? candidate : null;
    const closeReason = ['tab_hidden','control_hidden','page_exit','browser_leader_stop'].includes(cause)
      ? cause : 'operator_hold';
    const ownedSocket = scope ? retiring?.ws : null;
    if (ownedSocket) retiring.ws = null;
    if (retiring)
      this._stopLocalOperation("stopping", "Hold requested", closeReason);
    let result;
    try {
      result = await this._request("/api/hold", { arm_id: armId, ...(scope || {}),
        ...(scope && retiring ? {client_stop_reason:closeReason} : {}) });
    } finally {
      if(ownedSocket && ownedSocket.readyState < 2)ownedSocket.close(1000, closeReason);
    }
    if (!result.success)
      throw new StationError(
        result.message || "Hold not confirmed",
        "HOLD_UNCONFIRMED",
      );
    this._ownedArms.delete(armId);
    this._ownedGrants.delete(armId);
    if (this.state.arms?.[armId]) this.state.arms[armId].permission = false;
    this._notifyState(true);
    return result;
  }

  async setTorque(armId, enabled) {
    this._requireConnected();
    if (typeof enabled !== 'boolean') throw new StationError('Torque target must be boolean','INVALID_INPUT');
    const arm=this._arm(armId),generation=this._generation;
    const result=await this._request('/api/torque',{
      arm_id:armId,controller_session:arm.controller_session,enabled,
    });
    if(generation!==this._generation || this.state.arms?.[armId]?.controller_session!==arm.controller_session)
      throw new StationError('Torque reply belongs to a previous connection','CANCELED');
    if(!result.success)throw new StationError(result.message||'Torque change failed','TORQUE_REJECTED');
    this.state.arms[armId]={...this.state.arms[armId],measured_torque:result.measured_torque,
      ...(!enabled?{permission:false}:{})};
    if(!enabled){this._ownedArms.delete(armId);this._ownedGrants.delete(armId);}
    this._notifyState(true);
    return result;
  }

  _positions(positions, armId) {
    if (
      !positions ||
      typeof positions !== "object" ||
      Array.isArray(positions) ||
      !Object.keys(positions).length
    ) {
      throw new StationError(
        "A full named joint target is required",
        "INVALID_INPUT",
      );
    }
    const expected = this.state.joints?.[armId]?.name?.map((name) =>
      name.split("/").pop(),
    );
    if (
      expected &&
      (expected.length !== Object.keys(positions).length ||
        expected.some((name) => !Object.hasOwn(positions, name)))
    ) {
      throw new StationError(
        "Target must contain the full measured joint-name set",
        "INVALID_INPUT",
      );
    }
    return Object.fromEntries(
      Object.entries(positions).map(([name, value]) => [
        name,
        finite(value, name),
      ]),
    );
  }
  _gripper(value) {
    finite(value, "Gripper percentage");
    if (value < 0 || value > 100)
      throw new StationError(
        "Gripper percentage must be within 0–100",
        "INVALID_INPUT",
      );
    return value;
  }
  // Preview the exact semantic checks used by submit/updateStream; no I/O or grant.
  validatePayload(armId, type, mode, payload) {
    type = String(type).toUpperCase();
    mode = String(mode).toUpperCase();
    if (
      !["DIRECT", "TRAJECTORY", "MODEL"].includes(type) ||
      !["INLINE", "STREAM"].includes(mode)
    ) {
      throw new StationError(
        "Unknown operation type or delivery mode",
        "INVALID_INPUT",
      );
    }
    return type === "DIRECT" && mode === "STREAM"
      ? this._directTarget(armId, payload)
      : this._payload(type, payload, armId, mode);
  }

  _directTarget(armId, target) {
    allowedKeys(target, ["positions", "gripper", "gripper_unit"]);
    if (
      target.gripper_unit !== undefined &&
      target.gripper_unit !== "percent"
    ) {
      throw new StationError("Gripper units must be percent", "INVALID_INPUT");
    }
    return {
      positions: this._positions(target.positions, armId),
      gripper: this._gripper(target.gripper),
      gripper_unit: "percent",
    };
  }

  _payload(type, payload, armId, mode = "INLINE") {
    if (type === "MODEL") {
      allowedKeys(
        payload,
        mode === "STREAM"
          ? ["instruction"]
          : ["model_steps", "instruction", "duration_s"],
      );
      if (
        payload.model_steps &&
        (Object.hasOwn(payload, "instruction") ||
          Object.hasOwn(payload, "duration_s"))
      ) {
        throw new StationError(
          "Choose model_steps or a single instruction, not both",
          "INVALID_INPUT",
        );
      }
      const instruction = (value) => {
        if (
          typeof value !== "string" ||
          new TextEncoder().encode(value).length > 512
        ) {
          throw new StationError(
            "Instruction must contain at most 512 UTF-8 bytes",
            "INVALID_INPUT",
          );
        }
        return value;
      };
      if (mode === "STREAM")
        return { instruction: instruction(payload.instruction ?? "") };
      const steps = payload.model_steps || [
        {
          instruction: payload.instruction ?? "",
          duration_s: payload.duration_s,
        },
      ];
      if (!Array.isArray(steps) || !steps.length || steps.length > 16)
        throw new StationError("Expected 1–16 model steps", "INVALID_INPUT");
      return {
        model_steps: steps.map((step) => {
          allowedKeys(step, ["instruction", "duration_s"], "Model step");
          const result = { instruction: instruction(step.instruction ?? "") };
          if (step.duration_s != null && step.duration_s !== 0) {
            if (finite(step.duration_s, "Step duration") <= 0)
              throw new StationError(
                "Step duration must be positive",
                "INVALID_INPUT",
              );
            result.duration_s = step.duration_s;
          }
          return result;
        }),
      };
    }
    if (payload.cartesian || payload.payload_kind === "CARTESIAN_TARGET")
      return this._cartesianPayload(type, mode, payload, armId);
    allowedKeys(payload, ["points"]);
    const points = payload.points;
    const limit = type === "DIRECT" ? 16 : 256;
    if (!Array.isArray(points) || !points.length || points.length > limit)
      throw new StationError(`Expected 1–${limit} points`, "INVALID_INPUT");
    let previous = 0;
    return {
      points: points.map((point) => {
        allowedKeys(
          point,
          [
            "time_s",
            "positions",
            "gripper",
            "gripper_unit",
            "input_id",
            "velocities",
            "accelerations",
            "effort",
          ],
          "Point",
        );
        const time = finite(point.time_s, "Point time");
        if (time <= previous)
          throw new StationError(
            "Point times must be positive and increasing",
            "INVALID_INPUT",
          );
        previous = time;
        if (point.velocities || point.accelerations || point.effort)
          throw new StationError(
            "Only position/time trajectories are supported",
            "UNSUPPORTED_CAPABILITY",
          );
        const result = {
          time_s: time,
          positions: this._positions(point.positions, armId),
        };
        if (
          point.gripper_unit !== undefined &&
          point.gripper_unit !== "percent"
        )
          throw new StationError(
            "Gripper units must be percent",
            "INVALID_INPUT",
          );
        if (type === "DIRECT") result.gripper = this._gripper(point.gripper);
        else if (point.gripper !== undefined)
          throw new StationError(
            "Use DIRECT for explicit gripper targets; this trajectory gateway carries body joints only",
            "UNSUPPORTED_CAPABILITY",
          );
        return result;
      }),
    };
  }
  _cartesianPayload(type, mode, payload, armId) {
    if (type !== "TRAJECTORY" || mode !== "INLINE") {
      throw new StationError(
        "Cartesian input is supported only as an INLINE TRAJECTORY",
        "UNSUPPORTED_CAPABILITY",
      );
    }
    allowedKeys(payload, ["cartesian", "payload_kind"]);
    if (
      payload.payload_kind !== undefined &&
      payload.payload_kind !== "CARTESIAN_TARGET"
    ) {
      throw new StationError(
        "Cartesian payload kind must be CARTESIAN_TARGET",
        "INVALID_INPUT",
      );
    }
    const arms = this.state.resources?.arms || [];
    const resource = Array.isArray(arms)
      ? arms.find((arm) => arm.id === armId)
      : arms[armId];
    if (resource?.capabilities?.cartesian_endpoints !== true) {
      throw new StationError(
        "Cartesian endpoints are not enabled for this arm",
        "UNSUPPORTED_CAPABILITY",
      );
    }
    if (
      !Array.isArray(payload.cartesian) ||
      payload.cartesian.length < 1 ||
      payload.cartesian.length > 16
    ) {
      throw new StationError(
        "Expected 1–16 Cartesian endpoints",
        "INVALID_INPUT",
      );
    }
    const vector = (value, count, label) => {
      if (!Array.isArray(value) || value.length !== count)
        throw new StationError(
          `${label} requires ${count} finite values`,
          "INVALID_INPUT",
        );
      return value.map((item) => finite(item, label));
    };
    return {
      payload_kind: "CARTESIAN_TARGET",
      cartesian: payload.cartesian.map((target) => {
        allowedKeys(
          target,
          [
            "frame_id",
            "position",
            "orientation_mode",
            "orientation",
            "duration_s",
          ],
          "Cartesian endpoint",
        );
        if (
          typeof target.frame_id !== "string" ||
          !target.frame_id ||
          new TextEncoder().encode(target.frame_id).length > 128
        ) {
          throw new StationError(
            "Cartesian endpoint requires a configured frame ID",
            "INVALID_INPUT",
          );
        }
        if (resource.base_frame && target.frame_id !== resource.base_frame) {
          throw new StationError(
            "Cartesian frame must match the configured base frame",
            "INVALID_INPUT",
          );
        }
        const orientationMode = target.orientation_mode || "POSITION_ONLY";
        if (!["POSITION_ONLY", "STRICT_POSE"].includes(orientationMode)) {
          throw new StationError(
            "Unsupported Cartesian orientation mode",
            "UNSUPPORTED_CAPABILITY",
          );
        }
        const position = vector(target.position, 3, "Cartesian position");
        const orientation = vector(
          target.orientation ??
            (orientationMode === "POSITION_ONLY" ? [0, 0, 0, 1] : null),
          4,
          "Quaternion",
        );
        if (
          orientationMode === "STRICT_POSE" &&
          Math.abs(Math.hypot(...orientation) - 1) > 0.001
        ) {
          throw new StationError(
            "Strict-pose quaternion must be normalized",
            "INVALID_INPUT",
          );
        }
        const duration = finite(
          target.duration_s,
          "Cartesian endpoint duration",
        );
        if (duration < 0.001 || duration * 1000 > 0xffffffff) {
          throw new StationError(
            "Cartesian duration must be positive and representable in milliseconds",
            "INVALID_INPUT",
          );
        }
        return {
          frame_id: target.frame_id,
          position,
          orientation_mode: orientationMode,
          orientation,
          duration_s: duration,
        };
      }),
    };
  }
  _reserve(armId, type, mode, transport) {
    this._requireConnected();
    const arm = this._arm(armId);
    if (this._active)
      throw new StationError(
        "End the current operation before starting another",
        "BUSY",
      );
    const op = {
      localId:this.env.uuid(),
      armId,
      type,
      mode,
      transport,
      boot: arm.runtime_boot_id,
      session: arm.controller_session,
      principal: this.operatorSessionId,
      state: "submitting",
      grant: null,
      epoch: null,
      operationId: "",
      requestId: "",
      sequence: 0,
      nextRevision: 0,
      acceptedRevision: 0,
      windows: new Map(),
      generation: this._generation,
      timers: new Set(),
      pending: null,
      ending: false,
      lastPost: -Infinity,
      postBusy: false,
      finished: deferred(),
    };
    // The completion promise is optional for clients; prevent unobserved rejection.
    op.finished.promise.catch(noop);
    this._active = op;
    this._operationEvent(op, "submitting");
    return op;
  }
  _later(op, callback, ms) {
    const id = this.env.setTimeout(() => {
      op.timers.delete(id);
      if (this._active === op) callback();
    }, ms);
    op.timers.add(id);
    return id;
  }

  async submit(armId, type, mode, payload = {}, profileId = "", options = {}) {
    type = String(type).toUpperCase();
    mode = String(mode).toUpperCase();
    if (
      !["MODEL", "TRAJECTORY", "DIRECT"].includes(type) ||
      !["INLINE", "STREAM"].includes(mode)
    ) {
      throw new StationError(
        "Unknown operation type or delivery mode",
        "INVALID_INPUT",
      );
    }
    if (type === "DIRECT" && mode === "STREAM") {
      allowedKeys(payload, ["positions", "gripper", "gripper_unit"]);
      const target = Object.keys(payload).length
        ? this._directTarget(armId, payload)
        : null;
      const result = await this.startManual(armId, options);
      if (target) this.setManualTarget(target);
      return result;
    }
    if (type === "MODEL" && (!profileId || typeof profileId !== "string"))
      throw new StationError(
        "Select a registered policy profile",
        "INVALID_INPUT",
      );
    const normalized =
      mode === "INLINE" ? this._payload(type, payload, armId) : {};
    const initialPayload =
      mode === "STREAM" && Object.keys(payload).length
        ? this._payload(type, payload, armId, "STREAM")
        : null;
    if (
      options.duration_s != null &&
      options.duration_s !== 0 &&
      finite(options.duration_s, "Operation duration") <= 0
    ) {
      throw new StationError(
        "Operation duration must be positive or omitted",
        "INVALID_INPUT",
      );
    }
    const op = this._reserve(armId, type, mode, "http"),
      token = this.#token;
    op.requestId=this.env.uuid();
    op.initialPayload = initialPayload;
    const body = {
      arm_id: armId,
      runtime_boot_id: op.boot,
      controller_session: op.session,
      operator_session_id: op.principal,
      request_id: op.requestId,
      operation_type: type,
      mode,
      ...(profileId ? { profile_id: profileId } : {}),
      ...normalized,
      ...(options.duration_s ? { duration_s: options.duration_s } : {}),
    };
    try {
      const response = await this._request("/api/operate", body);
      if (this._active !== op || op.generation !== this._generation) {
        await this._cancelHttpOperation(op,token);
        throw new StationError(
          "Operation response belongs to a closed session",
          "CANCELED",
        );
      }
      if (response.request_id!==op.requestId)
        throw new StationError(
          "Gateway returned a different operation request ID",
          "INVALID_RESPONSE",
        );
      op.requestId = response.request_id;
      op.state = "preparing";
      this._operationEvent(op, "accepted");
      this._pollOperation(op);
      if (mode === "STREAM") this._httpTick(op);
      return this._publicOperation(op);
    } catch (error) {
      if (this._active === op) {
        const definitiveRejection =
          error.code === "HTTP_ERROR" &&
          error.status >= 400 &&
          error.status < 500;
        if (definitiveRejection)
          this._stopLocalOperation("error", error.message);
        else this._failOperation(op, error); // Accepted action + lost response is uncertain, never replay it.
      }
      throw error;
    }
  }

  async _pollOperation(op) {
    const started = this.env.now();
    try {
      const value = await this._request(
        `/api/operations/${encodeURIComponent(op.requestId)}`,
      );
      if (this._active !== op) return;
      if (value.done) {
        this._finishOperation(op, value.result);
        return;
      }
      this._acceptFeedback(op, value.feedback || {}, started);
    } catch (error) {
      if (this._active === op) {
        if(isTransientTransportError(error))this._operationDelay(op,'Operation status delayed; retrying this request ID.');
        else {this._failOperation(op, error);return;}
      }
    }
    if (this._active === op)
      this._later(
        op,
        () => this._pollOperation(op),
        this.timing.operationPollMs,
      );
  }
  _acceptFeedback(op, feedback, requestStarted = this.env.now()) {
    if (this._active !== op || !feedback.operation_id) return;
    if (
      feedback.arm_id !== op.armId ||
      feedback.runtime_boot_id !== op.boot ||
      feedback.controller_session !== op.session ||
      (op.operationId && feedback.operation_id !== op.operationId) ||
      (op.epoch !== null && feedback.operation_epoch !== op.epoch)
    ) {
      this._failOperation(
        op,
        new StationError(
          "Operation session changed; stale input discarded",
          "SESSION_CHANGED",
        ),
      );
      return;
    }
    op.transportNotice=null;
    if(feedback.last_accepted_input_id && feedback.last_accepted_input_id!==op.acceptedInputId)op.lastInputRejection=null;
    op.operationId = feedback.operation_id;
    op.epoch = feedback.operation_epoch;
    op.sequence = Math.max(op.sequence, Number(feedback.last_sequence) || 0);
    op.acceptedRevision = Number(feedback.last_accepted_semantic_revision) || 0;
    op.acceptedInputId = feedback.last_accepted_input_id || "";
    if (
      feedback.stream_ready &&
      ["READY", "ACTIVE", "PAUSED"].includes(feedback.phase) &&
      feedback.window_id
    ) {
      // These are local receipt/round-trip bounds only. The Pi remains the expiry authority.
      const deadline =
        requestStarted +
        Math.max(
          0,
          Math.min(250, Number(feedback.window_valid_for_ms) || 0) - 25,
        );
      op.windows.set(
        feedback.window_id,
        Math.min(op.windows.get(feedback.window_id) ?? Infinity, deadline),
      );
      for (const [id, expiry] of op.windows)
        if (expiry < this.env.now() - 1000) op.windows.delete(id);
      op.grant = {
        ...feedback,
        localDeadline: op.windows.get(feedback.window_id),
      };
      if (!op.ending) op.state = feedback.phase.toLowerCase();
    } else {
      op.grant = null;
      if (!op.ending) op.state = feedback.phase?.toLowerCase() || "preparing";
    }
    if (op.pickupIds?.has(op.acceptedInputId)) op.pickedUp = true;
    const pending = op.pending;
    const unsettled = feedback.reason === UNSETTLED_ENDPOINT;
    const inputReason = unsettled ? "" : feedback.reason || "";
    if (
      pending &&
      op.acceptedRevision === pending.revision &&
      op.acceptedInputId === pending.inputId
    ) {
      op.pending = null;
      pending.resolve({
        inputId: pending.inputId,
        semanticRevision: pending.revision,
      });
      this._operationEvent(op, "input-accepted");
    } else if (
      pending &&
      (op.acceptedRevision > pending.revision ||
        (pending.sent &&
          inputReason &&
          inputReason !== pending.initialReason))
    ) {
      op.pending = null;
      const error = new StationError(
        inputReason || "Input superseded by a newer revision",
        "INPUT_REJECTED",
      );
      pending.reject(error);
      this._error(error);
      this._operationEvent(op, "input-rejected", {
        detail: `${error.message}. The previous accepted intent may remain active.`,
      });
    }
    op.lastReason = inputReason;
    const { window_id, window_valid_for_ms, ...publicFeedback } = feedback;
    this._operationEvent(op, "feedback", { feedback: publicFeedback, detail: unsettled ? endpointWarning : "" });
    if (op.initialPayload && op.grant && !op.ending && this._active === op) {
      const payload = op.initialPayload;
      op.initialPayload = null;
      this.updateStream(payload).catch(noop);
    }
  }
  _frame(op, kind, extra = {}) {
    const grant = op.grant;
    if (!grant || this.env.now() >= grant.localDeadline) return null;
    return {
      arm_id: op.armId,
      operator_session_id: op.principal,
      frame_kind: kind,
      runtime_boot_id: op.boot,
      controller_session: op.session,
      operation_id: op.operationId,
      operation_epoch: op.epoch,
      window_id: grant.window_id,
      sequence: ++op.sequence,
      payload_kind: "NONE",
      ...extra,
    };
  }
  updateStream(payload) {
    const op = this._active;
    if (
      op?.type === "DIRECT" &&
      op.mode === "STREAM" &&
      op.transport === "websocket" &&
      !op.ending
    ) {
      this.setManualTarget(payload);
      return Promise.resolve({ staged: true, pickupPending: !op.pickedUp });
    }
    if (
      !op ||
      op.mode !== "STREAM" ||
      op.transport !== "http" ||
      op.ending ||
      !op.grant
    ) {
      throw new StationError(
        "Wait for an open MODEL or TRAJECTORY stream to become ready",
        "NOT_READY",
      );
    }
    if (op.pending)
      throw new StationError(
        "Wait for the pending sparse input acknowledgment",
        "INPUT_PENDING",
      );
    const body = this._payload(op.type, payload, op.armId, "STREAM");
    const revision = Math.max(op.nextRevision, op.acceptedRevision) + 1;
    if (!Number.isSafeInteger(revision))
      throw new StationError(
        "Start a new operation before revision exhaustion",
        "INVALID_INPUT",
      );
    op.nextRevision = revision;
    const pending = {
      ...deferred(),
      body,
      revision,
      inputId: this.env.uuid(),
      deadline: this.env.now() + this.timing.ackTimeoutMs,
      lastSent: -Infinity,
      initialReason: op.lastReason || "",
      sent: false,
    };
    op.pending = pending;
    this._operationEvent(op, "input-pending");
    return pending.promise;
  }
  async _httpTick(op) {
    if (this._active !== op || op.ending) return;
    const now = this.env.now();
    if (op.pending && now >= op.pending.deadline) {
      const pending=op.pending;op.pending=null;
      const error=new StationError('Input acknowledgment is unconfirmed; operation remains active while status is checked.','ACK_TIMEOUT');
      pending.reject(error);this._error(error);
      this._operationEvent(op,'input-unconfirmed',{detail:error.message});
    }
    if (!op.postBusy && op.grant) {
      let frame;
      const pending = op.pending;
      if (pending && now - pending.lastSent >= 150) {
        frame = this._frame(op, "COMMAND", {
          payload_kind: op.type === "MODEL" ? "MODEL_TASK" : "JOINT_TRAJECTORY",
          input_id: pending.inputId,
          semantic_revision: pending.revision,
          body: clone(pending.body),
        });
        if (frame) {
          pending.lastSent = now;
          pending.sent = true;
        }
      } else if (now - op.lastPost >= this.timing.heartbeatMs)
        frame = this._frame(op, "HEARTBEAT");
      if (frame) {
        op.postBusy = true;
        op.lastPost = now;
        try {
          await this._request("/api/stream", frame);
        } catch (error) {
          if (this._active === op) {
            if(isTransientTransportError(error))this._operationDelay(op,'Stream delivery delayed; checking scoped operation status.');
            else this._failOperation(op,error);
          }
        } finally {
          op.postBusy = false;
        }
      }
    }
    if (this._active === op) this._later(op, () => this._httpTick(op), 25);
  }

  _measuredTarget(armId) {
    const joints = this.state.joints?.[armId],
      arm = this._arm(armId);
    if (
      !arm.feedback_valid ||
      !joints?.name?.length ||
      joints.name.length !== joints.position?.length
    ) {
      throw new StationError(
        "Fresh measured joints are required for manual pickup",
        "NOT_READY",
      );
    }
    return {
      positions: this._positions(
        Object.fromEntries(
          joints.name.map((name, i) => [
            name.split("/").pop(),
            joints.position[i],
          ]),
        ),
        armId,
      ),
      gripper: this._gripper(arm.gripper_percent),
      gripper_unit: "percent",
    };
  }
  async startManual(armId, options = {}) {
    if (options.readLeader !== undefined && typeof options.readLeader !== "function")
      throw new StationError("Leader sample reader must be a function", "INVALID_INPUT");
    if (
      options.duration_s != null &&
      options.duration_s !== 0 &&
      finite(options.duration_s, "Operation duration") <= 0
    ) {
      throw new StationError(
        "Operation duration must be positive or omitted",
        "INVALID_INPUT",
      );
    }
    const seed = this._measuredTarget(armId);
    const op = this._reserve(armId, "DIRECT", "STREAM", "websocket");
    op.target = seed;
    op.targetEdited = false;
    op.pickupIds = new Set();
    op.readLeader = options.readLeader;
    op.onLeaderSent = options.onLeaderSent;
    if (op.readLeader) op.leaderReads = new AbortController();
    op.pickedUp = Boolean(op.readLeader);
    const opened = deferred();
    const ws = new this.env.WebSocket(
      this._url("/ws/control", true),
      this._socketProtocols(),
    );
    op.ws = ws;
    ws.onopen = () => {
      if (this._active !== op) {
        ws.close();
        return;
      }
      const goal = {
        arm_id: armId,
        runtime_boot_id: op.boot,
        controller_session: op.session,
        operator_session_id: op.principal,
        operation_type: "DIRECT",
        mode: "STREAM",
        input_semantics: op.readLeader ? "live_sample" : "persistent_target",
        ...(op.readLeader ? {source:"browser_leader"} : {}),
      };
      if (options.duration_s)
        goal.duration_s = finite(options.duration_s, "Operation duration");
      ws.send(JSON.stringify(goal));
      op.state = "preparing";
      this._operationEvent(op, "accepted");
      opened.resolve(this._publicOperation(op));
      if (op.readLeader) void this._leaderTick(op);
      else this._manualTick(op);
    };
    ws.onmessage = (event) => {
      if (this._active !== op) return;
      try {
        const data = JSON.parse(event.data);
        if (data.type === "grant") this._acceptFeedback(op, data.grant);
        else if (data.type === "state") {
          if (data.state) this.state.arms[armId] = data.state;
          if (data.joints) this.state.joints[armId] = data.joints;
          this._applyState(this.state);
        } else if(data.type==='input_rejected') {
          const reason=typeof data.reason==='string'?data.reason.slice(0,512):'Input rejected';
          if(op.lastInputRejection!==reason) {
            op.lastInputRejection=reason;
            this._operationEvent(op,'input-rejected',{detail:reason,
              ...(Number.isSafeInteger(data.sequence)?{sequence:data.sequence}:{})});
          }
        } else if (data.type === "result")
          this._finishOperation(op, data.result);
        else if (data.type === "error")
          this._failOperation(
            op,
            new StationError(
              data.reason || "Control rejected",
              "CONTROL_ERROR",
            ),
          );
      } catch (error) {
        this._failOperation(op, error);
      }
    };
    ws.onerror = () => {
      opened.reject(new StationError("Control socket failed", "SOCKET_ERROR"));
      this._failOperation(
        op,
        new StationError(
          "Control socket failed; no automatic reconnect",
          "SOCKET_ERROR",
        ),
      );
    };
    ws.onclose = (event) => {
      opened.reject(
        new StationError(
          "Control socket closed before opening",
          "SOCKET_CLOSED",
        ),
      );
      if (this._active === op)
        this._stopLocalOperation(
          "stopped",
          `Control socket closed${event?.code ? ` (WebSocket ${event.code})` : ""}; permission must be checked before a new operation`,
        );
    };
    this._later(
      op,
      () => {
        if (ws.readyState === 0) {
          const error = new StationError(
            "Control socket connection timed out",
            "TIMEOUT",
          );
          opened.reject(error);
          this._failOperation(op, error);
        }
      },
      this.timing.requestTimeoutMs,
    );
    return opened.promise;
  }
  setJogSource(readIntent) {
    if (this._active?.transport === "websocket") this._active.readJog = readIntent;
  }
  get usingJog() { return Boolean(this._active?.jogging); }

  async _leaderTick(op) {
    if (this._active !== op || op.ending) return;
    const started = this.env.now();
    const grant = op.grant;
    if (grant && started < grant.localDeadline && op.ws.readyState === 1 && op.ws.bufferedAmount === 0) {
      try {
        // One fresh USB read per send. A read that outlives its grant cannot
        // be stamped with a newer window, even if the tab was suspended.
        const sample = await op.readLeader({signal:op.leaderReads.signal});
        if (this._active !== op || op.ending || op.leaderReads.signal.aborted) return;
        if (op.ws.readyState === 1 && op.ws.bufferedAmount === 0 &&
            op.grant?.window_id === grant.window_id && this.env.now() < grant.localDeadline) {
          const body = this._directTarget(op.armId, sample);
          const frame = this._frame(op, "COMMAND", {
            payload_kind:"DIRECT_JOINT_TARGET", input_id:this.env.uuid(), body,
          });
          if (frame) {
            op.ws.send(JSON.stringify(frame));
            op.onLeaderSent?.(body);
          }
        }
      } catch (error) {
        if (this._active === op && !op.ending && !op.leaderReads.signal.aborted)
          this._failOperation(op, error instanceof Error ? error : new Error(String(error)), "leader_sample_error");
        return;
      }
    }
    if (this._active === op && !op.ending) {
      const delay = Math.max(0, this.timing.manualMs - (this.env.now()-started));
      this._later(op, () => { void this._leaderTick(op); }, delay);
    }
  }

  setManualTarget(target) {
    const op = this._active;
    // Controls can be edited before opening manual mode; this does not select an arm or send data.
    if (!op || op.transport !== "websocket" || op.ending) return false;
    // User-held browser intent, not a cached remote-leader sample.
    op.target = this._directTarget(op.armId, target);
    op.jogging = false;
    op.targetEdited = true;
    return true;
  }
  _manualTick(op) {
    if (this._active !== op || op.ending) return;
    if (op.ws.readyState === 1 && op.ws.bufferedAmount === 0 && op.grant) {
      try {
        let target = op.target;
        if (!op.pickedUp) {
          target = this._measuredTarget(op.armId);
          if (!op.targetEdited) op.target = clone(target);
        }
        const id = this.env.uuid();
        // Sample current input at send time so release and reversal supersede
        // the old direction even when no HTTP calculation has completed.
        const jog = op.pickedUp && op.readJog ? op.readJog() : null;
        if (this._active !== op || op.ending) return;
        const useJog = Boolean(jog || op.jogging);
        const neutral = {translation:[0,0,0], elevation:0, roll:0, level:1,
                         position_only:false, gripper_rate:0, gripper_target:null};
        const frame = this._frame(op, "COMMAND", {
          payload_kind: useJog ? "MANUAL_JOG" : "DIRECT_JOINT_TARGET",
          input_id: id,
          body: useJog ? (jog || neutral) : clone(target),
        });
        if (frame) {
          if (!op.pickedUp) {
            op.pickupIds.add(id);
            if (op.pickupIds.size > 32)
              op.pickupIds.delete(op.pickupIds.values().next().value);
          }
          op.ws.send(JSON.stringify(frame));
          op.jogging = useJog;
        }
      } catch (error) {
        if(error.code==='NOT_READY')this._operationDelay(op,'Waiting for fresh measured pickup; control connection remains open.');
        else {this._failOperation(op,error);return;}
      }
    }
    // Schedule from now: a delayed tab never emits a catch-up burst.
    this._later(op, () => this._manualTick(op), this.timing.manualMs);
  }

  async endOperation() {
    const op = this._active;
    if (!op) return null;
    if (op.ending) return op.finished.promise;
    if (op.mode === "INLINE") {
      await this.hold(op.armId);
      return null;
    }
    op.ending = true;
    op.state = "ending";
    if (op.pending) {
      op.pending.reject(
        new StationError(
          "Stream ended before input acknowledgment",
          "CANCELED",
        ),
      );
      op.pending = null;
    }
    this._operationEvent(op, "ending");
    const frame = this._frame(op, "END");
    if (
      !frame ||
      (op.transport === "websocket" &&
        (op.ws.readyState !== 1 || op.ws.bufferedAmount > 0))
    ) {
      await this.hold(op.armId);
      return null;
    }
    try {
      if (op.transport === "websocket") op.ws.send(JSON.stringify(frame));
      else await this._request("/api/stream", frame);
    } catch (error) {
      this._failOperation(op, error);
      throw error;
    }
    this._later(
      op,
      () =>
        this._failOperation(
          op,
          new StationError(
            "End was not confirmed; hold requested",
            "END_TIMEOUT",
          ),
        ),
      2000,
    );
    return op.finished.promise;
  }
  _finishOperation(op, result) {
    if (this._active !== op) return;
    op.state = result?.result_code === "COMPLETED" ? "done" : "ended";
    if (op.mode === "STREAM" || result?.result_code !== "COMPLETED")
      this._ownedArms.delete(op.armId);
    this._operationEvent(op, "result", {
      result,
      detail: result?.reason === UNSETTLED_ENDPOINT ? endpointWarning : result?.reason || "",
    });
    op.finished.resolve(result);
    this._clearOperation(op, "operation_result");
    // Successful INLINE deliberately does not send hold or revoke its retained grant.
  }
  _clearOperation(op, closeReason = "client_retired") {
    if (this._active === op) this._active = null;
    op.leaderReads?.abort();
    for (const timer of op.timers) this.env.clearTimeout(timer);
    op.timers.clear();
    op.grant = null;
    if (op.pending) {
      op.pending.reject(new StationError("Operation ended", "CANCELED"));
      op.pending = null;
    }
    if (op.ws && op.ws.readyState < 2) op.ws.close(1000, closeReason);
  }
  _stopLocalOperation(state, detail, closeReason = "client_retired") {
    const op = this._active;
    if (!op) return;
    if (state === "stopped" && op.transport === "websocket")
      this._ownedArms.delete(op.armId);
    op.state = "closed";
    this._operationEvent(op, "closed", { detail, terminalReason: state });
    op.finished.resolve(null);
    this._clearOperation(op, closeReason);
  }
  _failOperation(op, error, closeReason = "client_error") {
    if (this._active !== op) return;
    op.state = "error";
    this._operationEvent(op, "error", { detail: error.message });
    this._error(error);
    if (op.pending) {
      op.pending.reject(error);
      op.pending = null;
    }
    op.finished.reject(error);
    this._ownedArms.delete(op.armId);
    this._clearOperation(op, closeReason);
    // Closing a control WS already closes its exact native ownership binding.
    // HTTP failures retire only their request ID, never the whole arm.
    if(op.transport==='http')void this._cancelHttpOperation(op);
  }
  _operationDelay(op,detail) {
    if(this._active!==op || op.transportNotice===detail)return;
    op.transportNotice=detail;this._operationEvent(op,'transport-delayed',{detail});
  }
  async _cancelHttpOperation(op,token=this.#token) {
    try {
      if(!op.requestId)throw new StationError('Operation request identity is unavailable','CANCEL_UNCONFIRMED');
      const result=await this._request(`/api/operations/${encodeURIComponent(op.requestId)}/cancel`,
        {operator_session_id:op.principal},token);
      if(result.accepted!==true)throw new StationError(result.reason||'Scoped operation cancellation was not accepted','CANCEL_UNCONFIRMED');
      return true;
    } catch(error) {
      this._error(new StationError('Scoped operation cancellation could not be confirmed: '+error.message,'CANCEL_UNCONFIRMED'));
      return false;
    }
  }

  _socketProtocols() {
    return this.#token ? ["soarm_station", this.#token] : ["soarm_station"];
  }

  openCamera(cameraId, onFrame = this.callbacks.onCamera, resolution = "") {
    this._requireConnected();
    if (typeof cameraId !== "string" || !cameraId)
      throw new StationError("Camera ID required", "INVALID_INPUT");
    this.closeCamera(cameraId);
    const camera = {
      id: cameraId,
      onFrame,
      resolution,
      closed: false,
      cancelDecode: null,
      snapshotRequest: null,
      stopPeer: null,
      lastSourceTimeNs: null,
      socketFrames: 0,
      pending: null,
      urls: new Set(),
      current: null,
      times: [],
      ws: null,
      epoch: 0,
      retry: 0,
      reconnectTimer: null,
      watchdog: null,
      lastReceivedAt: this.env.now(),
    };
    this._cameras.set(cameraId, camera);
    if (typeof this.env.RTCPeerConnection === "function") void this._openCameraPeer(camera);
    else this._openCameraSocket(camera);
    return () => {
      if (this._cameras.get(cameraId) === camera) this.closeCamera(cameraId);
    };
  }
  _cameraWanted(camera) {
    return (
      this.connected &&
      !camera.closed &&
      this._cameras.get(camera.id) === camera
    );
  }
  async _openCameraPeer(camera) {
    const signaling = new AbortController();
    let peer, track, timer, lastFrameAt = null;
    const started = this.env.now();
    const current = () => this._cameraWanted(camera) && !signaling.signal.aborted;
    const close = () => {
      camera.stopPeer = null;
      signaling.abort();
      this.env.clearTimeout(timer);
      if (track) {
        track.onended = null;
        track.stop();
      }
      if (peer) {
        peer.ontrack = peer.onconnectionstatechange = peer.oniceconnectionstatechange = null;
        peer.close();
      }
    };
    const fallback = reason => {
      if (!current()) return;
      close();
      camera.onFrame({ cameraId:camera.id, state:"reconnecting", transport:"WebSocket", reason, retryInMs:0, url:null });
      if (this._cameraWanted(camera)) this._openCameraSocket(camera);
    };
    const watch = () => {
      if (!current()) return;
      const remaining = lastFrameAt === null ? 12000 - (this.env.now() - started)
        : 5000 - (this.env.now() - lastFrameAt);
      if (remaining <= 0) fallback("UDP camera video timed out");
      else timer = this.env.setTimeout(watch, remaining);
    };

    camera.stopPeer = close;
    try {
      peer = new this.env.RTCPeerConnection({iceServers:[]});
      peer.onconnectionstatechange = peer.oniceconnectionstatechange = () => {
        if (peer.connectionState === "failed" || peer.iceConnectionState === "failed")
          fallback("UDP camera connection failed");
      };
      peer.ontrack = event => {
        if (!current() || event.track.kind !== "video") return;
        track = event.track;
        track.onended = () => fallback("UDP camera video ended");
        const stream = event.streams[0] || new this.env.MediaStream([track]);
        camera.onFrame({
          cameraId:camera.id, state:"stream", transport:"WebRTC", stream,
          // The display reports local playout for the stall watchdog only.
          onVideoFrame:() => { if (current()) lastFrameAt = this.env.now(); },
          onPlaybackError:() => fallback("UDP camera video could not be displayed"),
        });
      };
      watch();
      peer.addTransceiver("video", {direction:"recvonly"});
      const offer = await peer.createOffer();
      if (!current()) return;
      await peer.setLocalDescription(offer);
      await gatheredIce(peer, signaling.signal);
      if (!current()) return;
      const body = {type:"offer", sdp:udpCandidatesOnly(peer.localDescription.sdp)};
      if (camera.resolution) body.resolution = camera.resolution;
      const answer = await this._request(`/api/cameras/${encodeURIComponent(camera.id)}/webrtc`, body, this.#token, signaling.signal);
      if (!current()) return;
      if (answer?.type !== "answer" || typeof answer.sdp !== "string")
        throw new StationError("Invalid camera signaling answer", "INVALID_RESPONSE");
      await peer.setRemoteDescription({type:"answer", sdp:udpCandidatesOnly(answer.sdp)});
    } catch (error) {
      fallback(error.message || "UDP camera unavailable");
    }
  }
  _openCameraSocket(camera) {
    if (!this._cameraWanted(camera)) return;
    camera.reconnectTimer = null;
    camera.pending = null;
    camera.socketFrames = 0;
    camera.times = [];
    camera.lastReceivedAt = this.env.now();
    const epoch = ++camera.epoch;
    let ws;
    try {
      const query = camera.resolution ? "?resolution=" + encodeURIComponent(camera.resolution) : "";
      ws = new this.env.WebSocket(
        this._url(`/ws/camera/${encodeURIComponent(camera.id)}${query}`, true),
        this._socketProtocols(),
      );
    } catch (error) {
      this._retryCamera(camera, "Camera WebSocket could not start: " + error.message);
      return;
    }
    camera.ws = ws;
    ws.binaryType = "blob";
    const current = () =>
      this._cameraWanted(camera) && camera.ws === ws && camera.epoch === epoch;
    let opened = false, received = false, errored = false;
    ws.onopen = () => {
      if (!current()) return;
      opened = true;
      camera.lastReceivedAt = this.env.now();
      this._watchCamera(camera, ws, epoch);
      camera.onFrame({ cameraId: camera.id, state: "waiting", transport: "WebSocket", url: null });
    };
    ws.onmessage = (event) => {
      if (!current() || typeof event.data === "string") return;
      received = true;
      camera.lastReceivedAt = this.env.now();
      camera.pending = event.data;
      this._cameraDecode(camera);
    };
    // Browsers send a generic error before the close event with its diagnostic code.
    ws.onerror = () => { errored = true; };
    ws.onclose = (event) => {
      if (!current()) return;
      const stage = !opened ? "during handshake" : !received ? "before its first frame" : "after receiving frames";
      const code = event?.code ? ` (${event.code})` : "";
      this._retryCamera(camera, `Camera WebSocket ${errored ? "failed" : "closed"} ${stage}${code}`);
    };
    camera.watchdog = this.env.setTimeout(() => {
      if (current() && !opened)
        this._retryCamera(camera, "Camera WebSocket handshake timed out after 10 s", true);
    }, 10000);
  }
  _watchCamera(camera, ws, epoch) {
    this.env.clearTimeout(camera.watchdog);
    camera.watchdog = this.env.setTimeout(
      () => {
        camera.watchdog = null;
        if (
          !this._cameraWanted(camera) ||
          camera.ws !== ws ||
          camera.epoch !== epoch
        )
          return;
        if (this.env.now() - camera.lastReceivedAt >= 5000)
          this._retryCamera(camera, camera.socketFrames
            ? "Camera WebSocket stopped receiving frames for 5 s"
            : "Camera WebSocket opened but no usable frame arrived for 5 s");
        else this._watchCamera(camera, ws, epoch);
      },
      Math.max(100, 5000 - (this.env.now() - camera.lastReceivedAt)),
    );
  }
  _retryCamera(camera, reason, useSnapshots = false) {
    if (!this._cameraWanted(camera) || camera.reconnectTimer !== null) return;
    const ws = camera.ws;
    camera.ws = null;
    ++camera.epoch;
    camera.pending = null;
    this.env.clearTimeout(camera.watchdog);
    camera.watchdog = null;
    if (ws && ws.readyState < 2) ws.close();
    camera.cancelDecode?.();
    camera.cancelDecode = null;
    camera.retry++;
    const fallback = useSnapshots || camera.retry >= 2;
    camera.onFrame({
      cameraId: camera.id,
      state: "reconnecting",
      transport: fallback ? "HTTPS" : "WebSocket",
      reason,
      retryInMs: fallback ? 0 : 500,
      url: null,
    });
    if (!this._cameraWanted(camera)) return;
    if (fallback) {
      void this._pollCameraImage(camera, camera.epoch);
    } else {
      camera.reconnectTimer = this.env.setTimeout(() => this._openCameraSocket(camera), 500);
    }
  }

  async _pollCameraImage(camera, epoch) {
    if (!this._cameraWanted(camera) || camera.epoch !== epoch) return;
    camera.reconnectTimer = null;
    const controller = new AbortController();
    camera.snapshotRequest = controller;
    const timeout = this.env.setTimeout(() => controller.abort(), this.timing.requestTimeoutMs);
    let retryDelay = 150;
    try {
      const query = camera.resolution ? "?resolution=" + encodeURIComponent(camera.resolution) : "";
      const response = await this.env.fetch(this._url(`/api/cameras/${encodeURIComponent(camera.id)}.jpg${query}`), {
        method: "GET", cache: "no-store", credentials: "same-origin", redirect: "error",
        headers: { Accept: "image/jpeg", ...(this.#token ? { Authorization: "Bearer " + this.#token } : {}) },
        signal: controller.signal,
      });
      if (!response.ok) throw Error(`Camera snapshot returned HTTP ${response.status}`);
      const stamp = response.headers.get("X-Source-Time-Ns");
      if (!stamp || !/^[1-9][0-9]*$/.test(stamp)) throw Error("Camera snapshot is missing its capture timestamp");
      if (stamp === camera.lastSourceTimeNs) {
        await response.body?.cancel();
      } else {
        const blob = await response.blob();
        if (!this._cameraWanted(camera) || camera.epoch !== epoch) return;
        if (await this._showCameraBlob(camera, blob, "HTTPS", stamp))
          camera.lastSourceTimeNs = stamp;
      }
      camera.retry = 0;
    } catch (error) {
      if (!this._cameraWanted(camera) || camera.epoch !== epoch) return;
      retryDelay = 1000;
      camera.onFrame({ cameraId: camera.id, state: "reconnecting", transport: "HTTPS",
        reason: controller.signal.aborted ? "Camera snapshot timed out" : error.message,
        retryInMs: retryDelay, url: null });
      camera.retry++;
    } finally {
      this.env.clearTimeout(timeout);
      if (camera.snapshotRequest === controller) camera.snapshotRequest = null;
      if (this._cameraWanted(camera) && camera.epoch === epoch) {
        // When both transports are unavailable, retry the primary socket.
        if (camera.retry >= 5) {
          camera.retry = 0;
          camera.reconnectTimer = this.env.setTimeout(() => this._openCameraSocket(camera), retryDelay);
        } else {
          camera.reconnectTimer = this.env.setTimeout(() => this._pollCameraImage(camera, epoch), retryDelay);
        }
      }
    }
  }

  async _cameraDecode(camera) {
    if (camera.cancelDecode || camera.closed || !camera.pending) return;
    const data = camera.pending, epoch = camera.epoch;
    camera.pending = null;
    try {
      if (await this._showCameraBlob(camera, data, "WebSocket", null)) {
        if (++camera.socketFrames >= 3) camera.retry = 0;
      }
    } catch (error) {
      if (!camera.closed && camera.epoch === epoch)
        this._retryCamera(camera, "Camera JPEG decode failed: " + error.message);
    }
    if (camera.closed || camera.epoch !== epoch) return;
    if (camera.pending) void this._cameraDecode(camera);
  }

  async _showCameraBlob(camera, data, transport, sourceTimeNs) {
    const epoch = camera.epoch;
    const blob = data instanceof Blob ? data : new Blob([data], { type: "image/jpeg" });
    const url = this.env.createObjectURL(blob);
    camera.urls.add(url);
    const interrupted = deferred();
    const cancel = () => interrupted.reject(Error("Camera decode canceled"));
    camera.cancelDecode = cancel;
    const timeout = this.env.setTimeout(() => interrupted.reject(Error("Camera JPEG decode timed out")), 5000);
    try {
      await Promise.race([this.env.decodeImage(url), interrupted.promise]);
      if (camera.closed || epoch !== camera.epoch) return false;
      const now = this.env.now();
      camera.times.push(now);
      if (camera.times.length > 30) camera.times.shift();
      const previous = camera.current;
      camera.current = url;
      camera.onFrame({
        cameraId: camera.id, state: "frame", transport, url, receivedAt: now,
        fps: camera.times.length > 1 && now > camera.times[0]
          ? ((camera.times.length - 1) * 1000) / (now - camera.times[0]) : null,
        sourceTimeNs, timestampSource: sourceTimeNs ? "source" : "browser-receipt",
      });
      if (previous) this.env.afterPaint(() => this._releaseCameraURL(camera, previous));
      return true;
    } finally {
      this.env.clearTimeout(timeout);
      if (camera.cancelDecode === cancel) camera.cancelDecode = null;
      if (camera.current !== url || camera.closed) this._releaseCameraURL(camera, url);
    }
  }
  _releaseCameraURL(camera, url) {
    if (camera.urls.delete(url)) this.env.revokeObjectURL(url);
  }
  closeCamera(cameraId) {
    const camera = this._cameras.get(cameraId);
    if (!camera) return;
    camera.closed = true;
    camera.stopPeer?.();
    camera.pending = null;
    this._cameras.delete(cameraId);
    this.env.clearTimeout(camera.reconnectTimer);
    this.env.clearTimeout(camera.watchdog);
    camera.reconnectTimer = null;
    camera.watchdog = null;
    ++camera.epoch;
    camera.snapshotRequest?.abort();
    camera.cancelDecode?.();
    camera.cancelDecode = null;
    if (camera.ws && camera.ws.readyState < 2) camera.ws.close();
    for (const url of [...camera.urls]) this._releaseCameraURL(camera, url);
  }
}

export default StationClient;
