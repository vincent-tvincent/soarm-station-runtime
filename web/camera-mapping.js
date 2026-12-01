import { getTabView, setTabView } from "./camera-layout.js";

export function assignSource(draft, role, device) {
  const updated = { ...draft };
  const previousRole = Object.keys(draft).find((key) => draft[key] === device);
  if (previousRole) updated[previousRole] = draft[role];
  updated[role] = device;
  return updated;
}

function sameMapping(left, right) {
  return Object.keys(left).every((role) => left[role] === right[role]);
}

export function mountCameraMapping(client, resetViews) {
  const byId = (suffix) => document.getElementById('camera-map-' + suffix);
  const toggle = byId('toggle'), panel = byId('panel'), roles = byId('roles');
  const apply = byId('apply'), save = byId('save'), revert = byId('revert');
  const refresh = byId('refresh'), status = byId('status');
  let state = null, draft = {}, busy = false, online = false, epoch = 0;

  function controls() {
    const editable = online && !busy && state && Object.keys(draft).length > 0;
    const dirty = state && !sameMapping(draft, state.active);
    toggle.disabled = !online;
    refresh.disabled = busy || !online;
    apply.disabled = !editable || !dirty;
    revert.disabled = !editable || sameMapping(draft, state.saved);
    save.disabled = !editable || dirty || sameMapping(state.active, state.saved);
    for (const select of roles.querySelectorAll('select')) select.disabled = !editable;
  }

  function draw() {
    roles.replaceChildren();
    for (const [role, device] of Object.entries(draft)) {
      const label = document.createElement('label');
      label.textContent = state.labels[role] || role;
      const select = document.createElement('select');
      for (const source of state.sources) {
        const path = source.device;
        const short = path.split('/').pop().replace(/^platform-/, '').replace(/-video-index0$/, '');
        const current = Object.keys(state.active).find((key) => state.active[key] === path);
        const view = current ? (state.labels[current] || current) : 'Unassigned';
        const option = new Option(view + ' · ' + short + ' · ' + (source.available ? source.node : 'Missing'), path);
        option.title = path;
        select.add(option);
      }
      select.value = device;
      select.onchange = () => {
        draft = assignSource(draft, role, select.value);
        for (const other of roles.querySelectorAll('select')) other.value = draft[other.dataset.role];
        status.textContent = 'Draft updated. Apply to switch the live feeds.';
        controls();
      };
      select.dataset.role = role;
      label.append(select);
      roles.append(label);
    }
    controls();
  }

  async function request(action) {
    if (busy || !online) return;
    const ticket = ++epoch;
    busy = true;
    controls();
    status.textContent = action === 'save' ? 'Saving camera profile…' : action ? 'Switching camera sources…' : 'Checking Pi capture devices…';
    try {
      const body = action ? { action, assignments: draft, revision: state.revision } : undefined;
      const next = await client.request('/api/camera-mapping', body);
      if (ticket !== epoch) return;
      resetViews(Object.keys(next.changed_at_ns || {}));
      state = next;
      draft = { ...state.active };
      draw();
      if (!Object.keys(draft).length) status.textContent = 'No physical camera roles are configured.';
      else if (action === 'save') status.textContent = 'Camera profile saved on the Pi.';
      else if (!sameMapping(state.active, state.saved)) status.textContent = 'Temporary mapping is live. Check the feeds, then save to keep it after restart.';
      else status.textContent = 'The live mapping matches the saved profile.';
    } catch (error) {
      if (ticket !== epoch) return;
      status.textContent = error.message + ' Refresh devices to check the current mapping.';
      state = null;
      draft = {};
      draw();
    } finally {
      if (ticket === epoch) { busy = false; controls(); }
    }
  }

  panel.hidden = getTabView('camera-mapping-open') !== true;
  toggle.setAttribute('aria-expanded', String(!panel.hidden));
  toggle.onclick = () => {
    panel.hidden = !panel.hidden;
    toggle.setAttribute('aria-expanded', String(!panel.hidden));
    setTabView('camera-mapping-open', !panel.hidden);
    if (!panel.hidden) request();
  };
  refresh.onclick = () => request();
  apply.onclick = () => request('apply');
  revert.onclick = () => {
    draft = { ...state.saved };
    draw();
    status.textContent = 'Saved assignments selected. Apply to switch the live feeds.';
  };
  save.onclick = () => {
    if (window.confirm('Overwrite the camera assignments in the Pi profile with the current live mapping?')) request('save');
  };
  controls();
  return { setConnected(value) {
    if (online === value) return;
    online = value;
    if (!online) {
      ++epoch; busy = false; state = null; draft = {}; draw();
      status.textContent = 'Reconnect to edit camera mapping.';
    } else if (!panel.hidden) request();
    controls();
  } };
}
