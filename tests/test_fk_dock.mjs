import assert from 'node:assert/strict';
import test from 'node:test';
import { getTabView, mountFKDock } from '../web/camera-layout.js';

import { mockTabStorage } from './fixtures/tab-storage.mjs';

test.beforeEach(mockTabStorage);

class Events {
  listeners = new Map();
  addEventListener(type, cb) { this.listeners.set(type, cb); }
  emit(type, fields = {}) {
    const e = {preventDefault(){this.prevented=true;}, stopPropagation(){this.stopped=true;}, ...fields};
    this.listeners.get(type)?.(e);
    return e;
  }
}
class Box extends Events {
  children = [];
  attributes = {};
  css = new Map();
  style = {setProperty:(k,v)=>this.css.set(k,v), removeProperty:k=>this.css.delete(k)};
  classes = new Set();
  classList = {toggle:(k,on)=>on?this.classes.add(k):this.classes.delete(k),
    add:k=>this.classes.add(k), remove:k=>this.classes.delete(k)};
  constructor(doc,width=0,height=0) { super();Object.assign(this,{ownerDocument:doc,width,height}); }
  get nextSibling() { const all=this.parentElement?.children||[];return all[all.indexOf(this)+1]??null; }
  insertBefore(child, anchor) {
    if(child.parentElement)child.parentElement.children=child.parentElement.children.filter(n=>n!==child);
    const at=anchor===null?this.children.length:this.children.indexOf(anchor);
    assert.ok(at>=0);this.children.splice(at,0,child);child.parentElement=this;
  }
  moveBefore(child, anchor) { this.insertBefore(child,anchor); }
  append(child) {this.insertBefore(child,null);}
  setAttribute(k,v) {this.attributes[k]=String(v);}
  getBoundingClientRect() {return {width:this.width,height:this.height};}
  focus(){this.ownerDocument.activeElement=this;}
  setPointerCapture(id){this.captured=id;}
  hasPointerCapture(id){return this.captured===id;}
  releasePointerCapture(){this.captured=null;}
}
function fixture() {
  const media=new Events();media.matches=false;
  let observer;
  const doc={defaultView:{matchMedia:()=>media,ResizeObserver:class {constructor(fn){observer=fn;}observe(){}}},
    createElement:()=>new Box(doc)};
  const workspace=new Box(doc), visuals=new Box(doc,1014,700), handle=new Box(doc,14,18);
  const split=new Box(doc),controls=new Box(doc),pose=new Box(doc),next=new Box(doc);
  const viewport = new Box(doc), stage = new Box(doc);
  split.closest = () => workspace;
  pose.querySelector = selector => selector === '.fk-viewport' ? viewport : null;
  split.append(controls);split.append(pose);split.append(next);
  pose.append(viewport);
  viewport.append(stage);
  mountFKDock(visuals,pose,handle);
  const toggle=viewport.children[1];
  return {workspace,visuals,handle,split,controls,pose,next,viewport,stage,toggle,media,resize:observer};
}

test('dock moves the same pose and toggle, then restores the exact sibling slot',()=>{
  const {workspace,visuals,handle,split,controls,pose,next,viewport,stage,toggle}=fixture();
  toggle.emit('click');
  assert.deepEqual(split.children,[controls,next]);
  assert.equal(pose.parentElement,visuals);
  assert.deepEqual(viewport.children,[stage,toggle],'the button overlays the stage outside its orbit gesture handlers');
  assert.ok(workspace.classes.has('fk-docked'));
  assert.equal(toggle.attributes['aria-pressed'],'true');
  assert.equal(handle.hidden,false);
  assert.equal(handle.attributes['aria-orientation'],'vertical');
  const activation=toggle.emit('keydown',{key:' '});
  assert.equal(activation.stopped,true);assert.equal(activation.prevented,undefined);
  toggle.emit('click');
  assert.deepEqual(split.children,[controls,pose,next]);
  assert.equal(toggle.attributes['aria-pressed'],'false');
  assert.equal(handle.hidden,true);
  assert.equal(visuals.css.has('--camera-track'),false);
});

test('primary pointer and keyboard transfer only the shared span, with clamp and cancel',()=>{
  const {visuals,handle,toggle,resize}=fixture();
  toggle.emit('click');
  assert.equal(visuals.css.get('--camera-track'),'550px');
  const event=(type,id,x,extras={})=>handle.emit(type,{pointerId:id,button:0,clientX:x,...extras});
  event('pointerdown',1,550,{button:2});assert.equal(handle.captured,undefined);
  event('pointerdown',5,550);assert.equal(handle.ownerDocument.activeElement,handle);
  event('pointermove',2,400);
  assert.equal(handle.attributes['aria-valuenow'],'550');
  event('pointermove',5,680);assert.equal(handle.attributes['aria-valuenow'],'680');
  event('pointerup',5,680);assert.equal(handle.captured,null);
  event('pointerdown',6,680);event('pointermove',6,1000);assert.equal(handle.attributes['aria-valuenow'],'760');
  event('pointercancel',6,1000);assert.equal(handle.attributes['aria-valuenow'],'680');
  assert.equal(handle.emit('keydown',{key:'ArrowRight'}).stopped,true);
  assert.equal(handle.attributes['aria-valuenow'],'700');
  handle.emit('keydown',{key:'End'});assert.equal(handle.attributes['aria-valuenow'],'760');
  handle.emit('keydown',{key:'Home'});assert.equal(handle.attributes['aria-valuenow'],'280');
  visuals.width=514;resize();assert.equal(handle.attributes['aria-valuemax'],'260');
  assert.equal(handle.attributes['aria-valuenow'],'250');
});

test('stacked mode adjusts camera height and preserves independent wide-screen preference',()=>{
  const {visuals,handle,toggle,media}=fixture();toggle.emit('click');
  handle.emit('keydown',{key:'ArrowRight'});assert.equal(handle.attributes['aria-valuenow'],'570');
  media.matches=true;media.emit('change');
  assert.equal(handle.attributes['aria-orientation'],'horizontal');
  assert.equal(handle.attributes['aria-valuenow'],'341');
  assert.equal(handle.emit('keydown',{key:'ArrowRight'}).prevented,undefined);
  handle.emit('keydown',{key:'ArrowDown',shiftKey:true});assert.equal(visuals.css.get('--camera-track'),'401px');
  media.matches=false;media.emit('change');
  assert.equal(handle.attributes['aria-valuenow'],'570');
});

test('a remount restores dock placement and both committed shares across screen sizes', () => {
  const first = fixture();
  first.toggle.emit('click');
  first.handle.emit('keydown', {key:'ArrowRight'});
  first.media.matches = true;
  first.media.emit('change');
  first.handle.emit('keydown', {key:'ArrowDown', shiftKey:true});
  const saved = getTabView('fk-dock');
  first.visuals.height = 120;
  first.resize();
  assert.deepEqual(getTabView('fk-dock'), saved, 'responsive limits should not rewrite a user choice');

  const restored = fixture();
  assert.equal(restored.toggle.attributes['aria-pressed'], 'true');
  assert.equal(restored.pose.parentElement, restored.visuals);
  assert.equal(restored.visuals.css.get('--camera-track'), '570px');
  restored.media.matches = true;
  restored.media.emit('change');
  assert.equal(restored.visuals.css.get('--camera-track'), '401px');
  restored.toggle.emit('click');
  const home = fixture();
  assert.equal(home.pose.parentElement, home.split);
  home.toggle.emit('click');
  assert.equal(home.visuals.css.get('--camera-track'), '570px');
});
