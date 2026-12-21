(shapeJSON, shapeDefaultsJSON, natives) => {
  'use strict';
  const parseJSON = JSON.parse;
  const defineProperty = Object.defineProperty;
  const shape = parseJSON(shapeJSON);
  const defaults = shape.defaults;
  for (const name of parseJSON(shapeDefaultsJSON)) {
    defineProperty(defaults, name, {
      configurable: true,
      enumerable: true,
      get() {
        const value = parseJSON(natives.shapeEntry('defaults', name));
        defineProperty(defaults, name, { configurable: true, enumerable: true, writable: true, value });
        return value;
      },
    });
  }
  const members = new Map();
  shape.members = name => {
    let value = members.get(name);
    if (!value) members.set(name, value = parseJSON(natives.shapeEntry('pr', name)));
    return value;
  };
  const ifaces = new Map();
  shape.iface = name => {
    let value = ifaces.get(name);
    if (!value) {
      const raw = natives.shapeEntry('iface', name);
      if (!raw) return undefined;
      ifaces.set(name, value = parseJSON(raw));
    }
    return value;
  };
  shape.ancestors = Object.create(null);
  return shape;
}
