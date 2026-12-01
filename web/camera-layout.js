// Dashboard view preferences belong to the current browser tab.
const tabViewPrefix = 'soarm.dashboard.view.v1.';

export function getTabView(key) {
  try {
    return JSON.parse(globalThis.sessionStorage.getItem(tabViewPrefix + key));
  } catch {
    return null;
  }
}

export function setTabView(key, value) {
  try {
    if (value == null) globalThis.sessionStorage.removeItem(tabViewPrefix + key);
    else globalThis.sessionStorage.setItem(tabViewPrefix + key, JSON.stringify(value));
  } catch { /* View controls still work when browser storage is unavailable. */ }
}

/** Pure geometry: image aspect ratios are width / height; all units are CSS px. */

function nonnegative(value, name) {
  if (typeof value !== "number" || !Number.isFinite(value) || value < 0) {
    throw new RangeError(`${name} must be a finite non-negative number`);
  }
  return value;
}

function nativeAspect(value) {
  if (typeof value !== "number" || !Number.isFinite(value) || value <= 0) {
    throw new RangeError("Camera aspect must be a finite positive number");
  }
  return value;
}

/** The centered native-ratio IMAGE rectangle, without a letterbox container. */
export function fitRect(width, height, aspect) {
  nonnegative(width, "width");
  nonnegative(height, "height");
  nativeAspect(aspect);
  if (width === 0 || height === 0) {
    return { x: width / 2, y: height / 2, width: 0, height: 0 };
  }
  let imageWidth;
  let imageHeight;
  if (width / height <= aspect) {
    imageWidth = width;
    imageHeight = width / aspect;
  } else {
    imageHeight = height;
    imageWidth = height * aspect;
  }
  return {
    x: (width - imageWidth) / 2,
    y: (height - imageHeight) / 2,
    width: imageWidth,
    height: imageHeight,
  };
}

/** Enumerate each unordered set partition once (Bell(6) = 203).
 * Row/column permutations do not affect available scale, so enumerating them
 * again would change only presentation order, not the maximum image area.
 */
function eachPartition(count, visit) {
  const groups = [];
  function next(index) {
    if (index === count) {
      visit(groups);
      return;
    }
    for (const group of groups) {
      group.push(index);
      next(index + 1);
      group.pop();
    }
    groups.push([index]);
    next(index + 1);
    groups.pop();
  }
  next(0);
}

function balancedGroups(order, count) {
  return Array.from({ length: count }, (_, i) =>
    order.slice(
      Math.floor((i * order.length) / count),
      Math.floor(((i + 1) * order.length) / count),
    ),
  );
}

function balancedExtentGroups(order, count, extent) {
  const groups = Array.from({ length: count }, () => []);
  const totals = new Array(count).fill(0);
  order.forEach((index, position) => {
    let target = position < count ? position : 0;
    if (position >= count) {
      for (let i = 1; i < count; i += 1) {
        if (totals[i] < totals[target]) target = i;
      }
    }
    groups[target].push(index);
    totals[target] += extent[index];
  });
  return groups;
}

/** Pack native-ratio images with the same IMAGE area, plus separate captions.
 *
 * Exact within the row/column-partition layout family for <= 6 cameras.
 * For larger sets, evaluate <= 256 deterministic candidate partitions, including
 * one-row/one-column baselines, sorted rows and balanced-extents arrangements.
 * This is not a claim of globally optimal arbitrary rectangle packing.
 *
 * Results retain input order. height includes captionHeight; imageHeight does
 * not. No integer rounding is applied, preserving equal area/native ratios.
 * Empty input returns []; a zero/infeasible region returns zero-sized centered
 * entries so callers can defer rendering until a usable region is available.
 */
export function packEqualCameras({
  width,
  height,
  aspects,
  gap = 10,
  captionHeight = 26,
}) {
  nonnegative(width, "width");
  nonnegative(height, "height");
  nonnegative(gap, "gap");
  nonnegative(captionHeight, "captionHeight");
  if (!Array.isArray(aspects)) throw new TypeError("aspects must be an array");
  aspects.forEach(nativeAspect);
  const count = aspects.length;
  if (!count) return [];
  const empty = () =>
    aspects.map(() => ({
      x: width / 2,
      y: height / 2,
      width: 0,
      height: 0,
      imageHeight: 0,
    }));
  if (width === 0 || height === 0 || captionHeight >= height) return empty();

  const roots = aspects.map(Math.sqrt);
  const inverseRoots = roots.map((value) => 1 / value);
  let best = null;

  function consider(groups, orientation) {
    let scale = Infinity;
    if (orientation === "rows") {
      let verticalCoefficient = 0;
      for (const group of groups) {
        const available = width - gap * (group.length - 1);
        if (available <= 0) return;
        const coefficient = group.reduce((sum, index) => sum + roots[index], 0);
        scale = Math.min(scale, available / coefficient);
        verticalCoefficient += Math.max(
          ...group.map((index) => inverseRoots[index]),
        );
      }
      const available =
        height - groups.length * captionHeight - gap * (groups.length - 1);
      if (available <= 0) return;
      scale = Math.min(scale, available / verticalCoefficient);
    } else {
      let horizontalCoefficient = 0;
      for (const group of groups) {
        const available =
          height - group.length * captionHeight - gap * (group.length - 1);
        if (available <= 0) return;
        const coefficient = group.reduce(
          (sum, index) => sum + inverseRoots[index],
          0,
        );
        scale = Math.min(scale, available / coefficient);
        horizontalCoefficient += Math.max(
          ...group.map((index) => roots[index]),
        );
      }
      const available = width - gap * (groups.length - 1);
      if (available <= 0) return;
      scale = Math.min(scale, available / horizontalCoefficient);
    }
    if (!Number.isFinite(scale) || scale <= 0) return;
    if (!best || scale > best.scale * (1 + 1e-12)) {
      best = { scale, orientation, groups: groups.map((group) => [...group]) };
    }
  }

  const all = aspects.map((_, index) => index);
  const visit = (groups) => {
    consider(groups, "rows");
    consider(groups, "columns");
  };
  if (count <= 6) {
    eachPartition(count, visit);
  } else {
    const seen = new Set();
    function boundedVisit(groups) {
      if (seen.size >= 256) return;
      // Preserve deterministic output order without evaluating duplicate sets.
      const normalized = groups
        .map((group) => [...group].sort((a, b) => a - b))
        .sort((a, b) => a[0] - b[0]);
      const key = normalized.map((group) => group.join(",")).join(";");
      if (seen.has(key)) return;
      seen.add(key);
      visit(normalized);
    }
    boundedVisit([all]);
    boundedVisit(all.map((index) => [index]));
    const sorted = [...all].sort((a, b) => aspects[a] - aspects[b] || a - b);
    const alternating = [];
    for (let low = 0, high = count - 1; low <= high; low += 1, high -= 1) {
      alternating.push(sorted[low]);
      if (low !== high) alternating.push(sorted[high]);
    }
    const groupCounts = new Set(
      Array.from({ length: Math.min(count, 12) }, (_, i) => i + 1),
    );
    const medianAspect = aspects[sorted[Math.floor(count / 2)]];
    const expectedRows =
      Math.sqrt(count) * Math.sqrt(height / width) * Math.sqrt(medianAspect);
    for (const center of [Math.sqrt(count), expectedRows]) {
      for (let delta = -3; delta <= 3; delta += 1) {
        const value = Math.max(1, Math.min(count, Math.round(center) + delta));
        if (Number.isFinite(value)) groupCounts.add(value);
      }
    }
    for (const order of [all, sorted, [...sorted].reverse(), alternating]) {
      for (const groups of groupCounts) {
        boundedVisit(balancedGroups(order, groups));
        boundedVisit(balancedExtentGroups(order, groups, roots));
        boundedVisit(balancedExtentGroups(order, groups, inverseRoots));
      }
    }
  }
  if (!best) return empty();

  // Tiny numerical inset avoids floating-point overflow of a boundary, without
  // snapping windows to pixel sizes or changing equal-area/aspect relationships.
  const scale = best.scale * (1 - 1e-12);
  const imageWidths = roots.map((value) => scale * value);
  const imageHeights = inverseRoots.map((value) => scale * value);
  const rects = new Array(count);
  if (best.orientation === "rows") {
    const rowHeights = best.groups.map(
      (group) => Math.max(...group.map((i) => imageHeights[i])) + captionHeight,
    );
    const totalHeight =
      rowHeights.reduce((sum, value) => sum + value, 0) +
      gap * (best.groups.length - 1);
    let y = (height - totalHeight) / 2;
    best.groups.forEach((group, row) => {
      const rowWidth =
        group.reduce((sum, i) => sum + imageWidths[i], 0) +
        gap * (group.length - 1);
      let x = (width - rowWidth) / 2;
      for (const i of group) {
        const windowHeight = imageHeights[i] + captionHeight;
        rects[i] = {
          x,
          y: y + (rowHeights[row] - windowHeight) / 2,
          width: imageWidths[i],
          height: windowHeight,
          imageHeight: imageHeights[i],
        };
        x += imageWidths[i] + gap;
      }
      y += rowHeights[row] + gap;
    });
  } else {
    const columnWidths = best.groups.map((group) =>
      Math.max(...group.map((i) => imageWidths[i])),
    );
    const totalWidth =
      columnWidths.reduce((sum, value) => sum + value, 0) +
      gap * (best.groups.length - 1);
    let x = (width - totalWidth) / 2;
    best.groups.forEach((group, column) => {
      const columnHeight =
        group.reduce((sum, i) => sum + imageHeights[i] + captionHeight, 0) +
        gap * (group.length - 1);
      let y = (height - columnHeight) / 2;
      for (const i of group) {
        rects[i] = {
          x: x + (columnWidths[column] - imageWidths[i]) / 2,
          y,
          width: imageWidths[i],
          height: imageHeights[i] + captionHeight,
          imageHeight: imageHeights[i],
        };
        y += imageHeights[i] + captionHeight + gap;
      }
      x += columnWidths[column] + gap;
    });
  }
  return rects;
}

export const CAMERA_LAYOUTS = ['equal', 'primary', 'floating'];

export function cameraViewPreferences(saved) {
  const positions = new Map();
  for (const [id, point] of Object.entries(saved?.positions || {})) {
    if (id && [point?.u, point?.v].every(n => Number.isFinite(n) && n >= 0 && n <= 1))
      positions.set(id, {u:point.u, v:point.v});
  }
  return {
    layout: CAMERA_LAYOUTS.includes(saved?.layout) ? saved.layout : 'equal',
    primary: typeof saved?.primary === 'string' ? saved.primary : '',
    positions,
  };
}

// Both workspace splits use this handle. Their owning views supply size limits
// and preferences because one resizes the first pane and the other the last.
export class PaneSeparator {
  constructor(handle, {host, measure, setSize, restore, commit, reset, direction = 1}) {
    this.handle = handle;
    this.host = host;
    this.measure = measure;
    this.setSize = setSize;
    this.restore = restore;
    this.commit = commit;
    this.reset = reset;
    this.direction = direction;
    this.drag = null;
    this.listeners = {
      pointerdown: event => this.start(event),
      pointermove: event => this.move(event),
      pointerup: event => this.endPointer(event, false),
      pointercancel: event => this.endPointer(event, true),
      lostpointercapture: event => this.endPointer(event, true),
      keydown: event => this.key(event),
    };
    for (const [type, listener] of Object.entries(this.listeners)) handle.addEventListener(type, listener);
  }
  start(event) {
    if (this.drag || event.button !== 0 || event.isPrimary === false) return;
    const state = this.measure();
    if (!state || !state.max) return;
    const axis = state.orientation === 'vertical' ? 'clientX' : 'clientY';
    event.preventDefault();
    event.stopPropagation();
    this.handle.focus({preventScroll:true});
    this.drag = {id:event.pointerId, axis, start:event[axis], state};
    this.host.classList.add('is-resizing');
    this.handle.setPointerCapture(event.pointerId);
  }
  move(event) {
    if (!this.drag || event.pointerId !== this.drag.id) return;
    event.preventDefault();
    const {axis, start, state} = this.drag;
    this.setSize(state.size + (event[axis] - start) * this.direction);
  }
  endPointer(event, cancel) {
    if (event.pointerId === this.drag?.id) this.finish(cancel);
  }
  finish(cancel) {
    if (!this.drag) return;
    const {id, state} = this.drag;
    this.drag = null;
    this.host.classList.remove('is-resizing');
    if (cancel) this.restore(state);
    else this.commit?.();
    if (this.handle.hasPointerCapture(id)) this.handle.releasePointerCapture(id);
  }
  key(event) {
    if (this.drag || event.altKey || event.ctrlKey || event.metaKey) return;
    const state = this.measure();
    if (!state || !state.max) return;
    const arrows = state.orientation === 'vertical' ? ['ArrowLeft','ArrowRight'] : ['ArrowUp','ArrowDown'];
    const step = (event.shiftKey ? 60 : 20) * this.direction;
    const sizes = {[arrows[0]]:state.size-step, [arrows[1]]:state.size+step, Home:state.min, End:state.max};
    if (!Object.hasOwn(sizes, event.key)) return;
    event.preventDefault();
    event.stopPropagation();
    if (event.key === 'Home' && this.reset) this.reset();
    else {
      this.setSize(sizes[event.key]);
      this.commit?.();
    }
  }
  dispose() {
    this.finish(true);
    for (const [type, listener] of Object.entries(this.listeners)) this.handle.removeEventListener(type, listener);
  }
}

// Resize the visual panes within the existing Observation grid track. The
// Operator panel always uses its original outer-grid track.
export function mountFKDock(visuals, pose, divider) {
  const doc = pose.ownerDocument;
  const home = pose.parentElement;
  const nextAtHome = pose.nextSibling;
  const split = home.closest('.operations-workspace');
  const toggle = doc.createElement('button');
  toggle.type = 'button';
  toggle.id = 'fk-dock-toggle';
  toggle.className = 'primary';
  toggle.setAttribute('aria-controls', 'manual-fk');
  pose.querySelector('.fk-viewport').append(toggle);

  const narrow = doc.defaultView.matchMedia('(max-width: 719px)');
  // Keep horizontal and vertical choices independent as the screen rotates.
  const preferred = {vertical: .55, horizontal: .5};
  const saved = getTabView('fk-dock');
  for (const axis of Object.keys(preferred)) {
    const share = saved?.[axis];
    if (Number.isFinite(share) && share >= 0 && share <= 1) preferred[axis] = share;
  }
  let docked = false;
  const save = () => setTabView('fk-dock', {docked, ...preferred});

  function metrics() {
    const stacked = narrow.matches;
    const orientation = stacked ? 'horizontal' : 'vertical';
    const axis = stacked ? 'height' : 'width';
    const space = Math.max(0, visuals.getBoundingClientRect()[axis] - divider.getBoundingClientRect()[axis]);
    const min = Math.min(stacked ? 220 : 280, Math.floor(space / 2));
    const max = Math.max(min, space - Math.min(stacked ? 220 : 240, Math.floor(space / 2)));
    const size = Math.max(min, Math.min(max, Math.round(preferred[orientation] * space)));
    return {orientation, space, min, max, size};
  }
  function reflow() {
    if (!docked) return;
    const {orientation, size, min, max} = metrics();
    visuals.style.setProperty('--camera-track', size + 'px');
    divider.setAttribute('aria-orientation', orientation);
    divider.setAttribute('aria-valuemin', String(min));
    divider.setAttribute('aria-valuemax', String(max));
    divider.setAttribute('aria-valuenow', String(size));
    divider.setAttribute('aria-valuetext', `Camera view ${size} pixels ${orientation === 'vertical' ? 'wide' : 'high'}`);
  }
  function resize(size) {
    const {orientation, space, min, max} = metrics();
    if (!space) return;
    preferred[orientation] = Math.max(min, Math.min(max, size)) / space;
    reflow();
  }
  const separator = new PaneSeparator(divider, {
    host: visuals,
    measure: () => {
      if (!docked) return null;
      const state = metrics();
      return {...state, originalShare:preferred[state.orientation]};
    },
    setSize: resize,
    commit: save,
    restore: state => {
      preferred[state.orientation] = state.originalShare;
      reflow();
    },
  });
  function updateToggle() {
    toggle.textContent = docked ? 'Return' : 'Dock';
    const label = docked ? 'Return arm pose to operator panel' : 'Dock arm pose';
    toggle.setAttribute('aria-label', label);
    toggle.setAttribute('aria-pressed', String(docked));
    toggle.title = label;
  }
  updateToggle();
  toggle.addEventListener('keydown', event => {
    // Space belongs to this focused button; it is also a global IK preset key.
    if (event.key === ' ' || event.key === 'Enter') event.stopPropagation();
  });
  function setDocked(value) {
    docked = value;
    const parent = docked ? visuals : home;
    const before = docked ? null : nextAtHome;
    // A state-preserving DOM move also retains keyboard focus on current browsers.
    if (typeof parent.moveBefore === 'function') parent.moveBefore(pose, before);
    else {
      const focus = doc.activeElement;
      parent.insertBefore(pose, before);
      if (focus && pose.contains(focus) && doc.activeElement !== focus) focus.focus({preventScroll:true});
    }
    split.classList.toggle('fk-docked', docked);
    divider.hidden = !docked;
    if (docked) reflow(); else visuals.style.removeProperty('--camera-track');
    updateToggle();
  }
  if (saved?.docked === true) setDocked(true);
  toggle.addEventListener('click', () => {
    separator.finish(false);
    setDocked(!docked);
    save();
  });

  narrow.addEventListener('change', () => {separator.finish(true); reflow();});
  new doc.defaultView.ResizeObserver(reflow).observe(visuals);
}
