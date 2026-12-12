((snapshot, digest, deliver, id) => {
  const arg = digest === undefined ? undefined : { content: digest };
  const opts = [arg, undefined, undefined, undefined];
  const box = { done: false, value: '', async: false };
  snapshot(value => {
    const text = typeof value === 'string' ? value : String(value);
    if (!box.done) { box.done = true; box.value = text; }
    if (box.async) deliver(id, text);
  }, opts);
  return box;
})
