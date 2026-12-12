(record => {
  let skip = Math.floor(Math.random() * 200);
  return [
    (u, w, B, F) => {
      const name = w ? 'h' : B ? 'u' : 'k';
      if (name !== 'k') {
        if (F !== 0) record('ec', name, 1), record('el', name, u);
      } else if (skip <= 0) {
        record('ec', name, 1), record('el', name, u);
        skip = Math.floor(Math.random() * 200);
      } else skip--;
    },
    [
      (u, w) => record('el', u, w),
      u => record('cec', String(u), 1),
      u => record('od/p', '', u),
      (u, w) => record('od/n', u, w),
    ],
  ];
})
