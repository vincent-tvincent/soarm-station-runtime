export function mockTabStorage(t) {
  const original = Object.getOwnPropertyDescriptor(globalThis, 'sessionStorage');
  const cache = new Map();
  Object.defineProperty(globalThis, 'sessionStorage', {configurable:true, value:{
    getItem: key => cache.get(key) ?? null,
    setItem: (key, value) => cache.set(key, value),
    removeItem: key => cache.delete(key),
  }});
  t.after(() => {
    if (original) Object.defineProperty(globalThis, 'sessionStorage', original);
    else delete globalThis.sessionStorage;
  });
}
