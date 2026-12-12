(() => {
  'use strict';
  const typesCache = Object.create(null);
  const typesList = t => typeof t === 'string' ? (typesCache[t] || (typesCache[t] = t.split(','))) : t;
  const settingsSpots = [['selector', 'button', 'span'], ['row', 'li', 'h3'], ['level', 'mat-select', 'span'], ['option', 'mat-option', 'span'], ['system', 'button', 'span'], ['instructions', 'textarea', ''], ['close', 'button', 'span'], ['grounding', 'button', 'span'], ['functions', 'button', 'span'], ['edit', 'button', 'span'], ['declarations', 'textarea', ''], ['save', 'button', 'span'], ['all', 'button', 'span']];
  const valueSetter = s => s.textareaSetter || (s.textareaSetter = s.g.Object.getOwnPropertyDescriptor(s.g.HTMLTextAreaElement.prototype, 'value').set);
  const ensurePrompt = s => {
    if (s.promptBox) return;
    const document = s.g.document;
    s.promptBox = document.querySelector('ms-prompt-box');
    if (!s.promptBox) {
      s.promptBox = document.body.appendChild(document.createElement('ms-prompt-box'));
      s.textarea = s.promptBox.appendChild(document.createElement('textarea'));
      s.runBox = document.body.appendChild(document.createElement('ms-run-button'));
      s.run = s.runBox.appendChild(document.createElement('button'));
      s.runLabel = s.run.appendChild(document.createElement('span'));
    } else {
      s.textarea = s.promptBox.querySelector('textarea');
      s.runBox = document.querySelector('ms-run-button');
      s.run = s.runBox.querySelector('button');
      s.runLabel = s.run.firstElementChild;
    }
  };
  const ensureFunc = s => {
    if (s.funcChunk) return;
    const document = s.g.document;
    s.funcChunk = document.querySelector('ms-function-call-chunk');
    if (!s.funcChunk) {
      s.funcChunk = document.body.appendChild(document.createElement('ms-function-call-chunk'));
      s.form = s.funcChunk.appendChild(document.createElement('form'));
      s.fieldHost = s.form.appendChild(document.createElement('ms-input-field'));
      s.fieldWrap1 = s.fieldHost.appendChild(document.createElement('div'));
      s.fieldWrap2 = s.fieldWrap1.appendChild(document.createElement('div'));
      s.field = s.fieldWrap2.appendChild(document.createElement('input'));
      s.send = s.form.appendChild(document.createElement('button'));
    } else {
      s.form = s.funcChunk.querySelector('form');
      s.field = s.form.querySelector('input');
      s.fieldWrap2 = s.field.parentElement;
      s.fieldWrap1 = s.fieldWrap2.parentElement;
      s.fieldHost = s.fieldWrap1.parentElement;
      s.send = s.form.querySelector('button');
    }
  };
  const ensureSettings = s => {
    if (s.settingsRoot) return;
    const document = s.g.document;
    s.settingsRoot = document.querySelector('ms-run-settings');
    s.settingsNodes = Object.create(null);
    s.settingsTargets = Object.create(null);
    if (!s.settingsRoot) {
      s.settingsRoot = document.body.appendChild(document.createElement('ms-run-settings'));
      for (let i = 0; i < settingsSpots.length; i++) {
        const [spot, tag, inner] = settingsSpots[i];
        const node = s.settingsRoot.appendChild(document.createElement(tag));
        const target = inner ? node.appendChild(document.createElement(inner)) : node;
        s.settingsNodes[spot] = node;
        s.settingsTargets[spot] = target;
      }
    } else {
      const kids = s.settingsRoot.children;
      for (let i = 0; i < settingsSpots.length; i++) {
        const spot = settingsSpots[i][0];
        const node = kids[i];
        s.settingsNodes[spot] = node;
        s.settingsTargets[spot] = node.firstElementChild ?? node;
      }
    }
  };
  const ensureNewChat = s => {
    if (s.toolbarBox) return;
    const document = s.g.document;
    s.toolbarBox = document.querySelector('ms-playground-toolbar');
    if (!s.toolbarBox) {
      s.toolbarBox = document.body.appendChild(document.createElement('ms-playground-toolbar'));
      s.toolbar = s.toolbarBox.appendChild(document.createElement('button'));
      s.toolbarSpan = s.toolbar.appendChild(document.createElement('span'));
      const overlay = document.body.appendChild(document.createElement('ms-dialog-overlay'));
      s.backdrop = overlay.appendChild(document.createElement('div'));
      s.dialog = overlay.appendChild(document.createElement('mat-dialog-container'));
      s.discard = s.dialog.appendChild(document.createElement('button'));
      s.discardSpan = s.discard.appendChild(document.createElement('span'));
      s.category = document.body.appendChild(document.createElement('ms-zero-state')).appendChild(document.createElement('button'));
    } else {
      s.toolbar = s.toolbarBox.querySelector('button');
      s.toolbarSpan = s.toolbar.firstElementChild;
      s.backdrop = document.querySelector('ms-dialog-overlay').firstElementChild;
      s.dialog = document.querySelector('mat-dialog-container');
      s.discard = s.dialog.querySelector('button');
      s.discardSpan = s.discard.firstElementChild;
      s.category = document.querySelector('ms-zero-state').querySelector('button');
    }
  };
  const ensureTurn = s => {
    if (s.turn) return;
    const document = s.g.document;
    s.turn = document.querySelector('ms-chat-turn');
    if (!s.turn) {
      s.turnWrap = document.body.appendChild(document.createElement('div'));
      s.turn = s.turnWrap.appendChild(document.createElement('ms-chat-turn'));
      s.turnP = s.turn.appendChild(document.createElement('p'));
      const svg = 'http://www.w3.org/2000/svg';
      s.turnDiv = s.turn.appendChild(document.createElement('div'));
      s.rerun = s.turnDiv.appendChild(document.createElement('button'));
      s.rerunSvg = s.rerun.appendChild(document.createElementNS(svg, 'svg'));
      s.rerunG = s.rerunSvg.appendChild(document.createElementNS(svg, 'g'));
      s.rerunPath = s.rerunG.appendChild(document.createElementNS(svg, 'path'));
    } else {
      s.turnWrap = s.turn.parentElement;
      s.turnP = s.turn.firstElementChild;
      s.rerun = s.turn.querySelector('button');
      s.turnDiv = s.rerun.parentElement;
      s.rerunSvg = s.rerun.querySelector('svg');
      s.rerunG = s.rerun.querySelector('g');
      s.rerunPath = s.rerun.querySelector('path');
    }
  };
  const settingRect = (name, iw, col) => {
    switch (name) {
      case 'selector': return [col + 16.8, 60, 268, 99];
      case 'row': return [iw - 553, 256, 540, 50];
      case 'level': return [col + 24.8, 290, 252, 24];
      case 'option': return [col + 16, 330, 268, 48];
      case 'system': return [col + 16.8, 167, 268, 63];
      case 'instructions': return [iw - 525, 356, 500, 300];
      case 'close': return [iw - 47, 13, 40, 40];
      case 'grounding': return [iw - 50, 549, 36, 20];
      case 'functions': return [iw - 50, 502, 36, 20];
      case 'edit': return [iw - 104.2, 476, 51, 32];
      case 'declarations': return [iw / 2 - 300, 110, 600, 320];
      case 'save': return [iw / 2 + 303, 618, 104, 36];
      case 'all': return [iw - 550, 117, 80, 36];
      default: return null;
    }
  };
  const spotOf = (s, name, iw, ih, rounds) => {
    const section = Math.max(iw - 520, 220);
    const box = Math.min(section, 1000);
    const left = 220 + (section - box) / 2;
    switch (name) {
      case 'prompt':
        return { target: s.textarea, point: [Math.round(left + box / 2), Math.round(ih - 94.5)], nodes: [s.textarea, s.promptBox], rects: [[left + 25, ih - 105, box - 50, 21], [left + 25, ih - 105, box - 50, 36]] };
      case 'run': {
        const x = Math.fround(left + box - 126.2);
        const y = ih - 59;
        const button = [x, y, Math.fround(101.2), 32];
        return { target: s.runLabel, point: [Math.round(x + Math.fround(101.2) / 2), y + 16], nodes: [s.runLabel, s.run, s.runBox], rects: [[Math.fround(x + 45), y + 6, Math.fround(24.2), 20], button, button] };
      }
      case 'turn': {
        const top = Math.min(197.5 + 212 * (rounds - 1), ih - 307.5);
        return { target: s.turnP, point: [Math.round(left + box / 2), Math.round(top + 62.75)], nodes: [s.turn], rects: [[left, top, box, 125.5]] };
      }
      case 'rerun': {
        const top = Math.min(197.5 + 212 * (rounds - 1), ih - 307.5);
        const icon = [Math.fround(left + box - 81 + 25 / 60), Math.fround(top - 10.5 - 5 / 60), Math.fround(15 + 11 / 60), Math.fround(15 + 11 / 60)];
        return { target: s.rerunPath, point: [Math.round(left + box - 73), Math.round(top - 3)], nodes: [s.rerunPath, s.rerunG, s.rerunSvg, s.rerun, s.turnDiv], rects: [icon, icon, [left + box - 83, top - 13, 20, 20], [left + box - 89, top - 19, 32, 32], [left + box - 133, top - 23, 120, 40]] };
      }
      case 'content': {
        const top = Math.min(197.5 + 212 * (rounds - 1), ih - 307.5);
        return { target: s.turnWrap, point: [Math.round(left + box - 73), Math.round(top - 3)], nodes: [s.turnWrap], rects: [[left, 88, box, top + 81.5]] };
      }
      case 'answer': {
        const top = Math.min(197.5 + 212 * (rounds - 1), ih - 307.5);
        return { target: s.turnP, point: [Math.round(left + box - 73), Math.round(top - 3)], nodes: [s.turnP, s.turnWrap], rects: [[left, 88, box, top + 81.5], [left, 88, box, top + 81.5]] };
      }
      case 'result': {
        const top = Math.min(197.5 + 212 * (rounds - 1), ih - 307.5);
        const fieldRect = [left + 26, top + 231.5, Math.fround(box - 120 - 1 / 3), 32];
        const formRect = [left + 14, top + 193.5, box - 28, 82];
        return { target: s.field, point: [Math.round(left + 26 + (box - 120 - 1 / 3) / 2), Math.round(top + 247.5)], nodes: [s.field, s.fieldWrap2, s.fieldWrap1, s.fieldHost, s.form], rects: [fieldRect, fieldRect, fieldRect, [left + 26, top + 205.5, Math.fround(box - 120 - 1 / 3), 58], formRect] };
      }
      case 'submit': {
        const top = Math.min(197.5 + 212 * (rounds - 1), ih - 307.5);
        const formRect = [left + 14, top + 193.5, box - 28, 82];
        return { target: s.send, point: [Math.round(left + box - 86 - 1 / 3 + (60 + 1 / 3) / 2), Math.round(top + 247.5)], nodes: [s.send, s.form], rects: [[Math.fround(left + box - 86 - 1 / 3), top + 231.5, Math.fround(60 + 1 / 3), 32], formRect] };
      }
      case 'newchat':
        return { target: s.toolbarSpan, point: [iw - 372, 32], nodes: [s.toolbarSpan, s.toolbar], rects: [[iw - 384, 20, 24, 24], [iw - 392, 12, 40, 40]] };
      case 'backdrop':
        return { target: s.backdrop, point: [iw - 372, 32], nodes: [s.backdrop], rects: [[0, 0, iw, ih]] };
      case 'discard': {
        const dp = [Math.round(iw / 2 + 137), Math.round(ih / 2 + 33.5)];
        return { target: s.discardSpan, point: dp, nodes: [s.discardSpan, s.discard, s.dialog], rects: [[dp[0] - 63, dp[1] - 10, 126, 20], [dp[0] - 75, dp[1] - 18, 150, 36], [iw / 2 - 280, ih / 2 - 110, 560, 220]] };
      }
      case 'category': {
        const dp = [Math.round(iw / 2 + 137), Math.round(ih / 2 + 33.5)];
        return { target: s.category, point: dp, nodes: [s.category], rects: [[dp[0] - 120, dp[1] - 40, 240, 80]] };
      }
      default: {
        const col = iw - 300;
        const rect = settingRect(name, iw, col);
        const node = s.settingsNodes[name];
        const target = s.settingsTargets[name];
        return { target, point: [Math.round(rect[0] + rect[2] / 2), Math.round(rect[1] + rect[3] / 2)], nodes: target === node ? [node, s.settingsRoot] : [target, node, s.settingsRoot], rects: target === node ? [rect, [col, 0, 300, ih]] : [rect, rect, [col, 0, 300, ih]] };
      }
    }
  };
  const focusableOf = (s, name) => {
    switch (name) {
      case '': return null;
      case 'prompt': return s.textarea;
      case 'run': return s.run;
      case 'rerun': return s.rerun;
      case 'result': return s.field;
      case 'submit': return s.send;
      case 'newchat': return s.toolbar;
      case 'dialog': return s.dialog;
      default: return s.settingsNodes[name] ?? null;
    }
  };
  const doPrompt = (s, text) => {
    ensurePrompt(s);
    valueSetter(s).call(s.textarea, text);
    s.textarea.dispatchEvent(new s.g.InputEvent('input', { bubbles: true, inputType: 'insertText', data: text }));
    s.textarea.dispatchEvent(new s.g.Event('change', { bubbles: true }));
    return s.textarea.value === text;
  };
  const doMouse = (s, input, from, to, blurred, focused, rounds, types) => {
    ensurePrompt(s);
    ensureFunc(s);
    ensureSettings(s);
    ensureNewChat(s);
    ensureTurn(s);
    const iw = s.g.innerWidth, ih = s.g.innerHeight;
    const spot = spotOf(s, to, iw, ih, rounds);
    let leftTarget = null;
    let movement;
    if (from) {
      const fromSpot = from === to ? spot : spotOf(s, from, iw, ih, rounds);
      leftTarget = fromSpot.target;
      movement = from === to ? [0, 0] : [spot.point[0] - fromSpot.point[0], spot.point[1] - fromSpot.point[1]];
    } else {
      movement = [0, 0];
    }
    input(spot.nodes, spot.rects, spot.target, leftTarget, spot.point, movement, focusableOf(s, blurred), focusableOf(s, focused), typesList(types));
  };
  const doKey = (s, input, text, types, target) => {
    ensurePrompt(s);
    ensureFunc(s);
    ensureSettings(s);
    const element = target === 'result' ? s.field : target === 'prompt' ? s.textarea : s.settingsNodes[target];
    input(element, text, typesList(types));
    return element.value === text;
  };
  const doClear = s => {
    if (!s.promptBox) {
      s.promptBox = s.g.document.querySelector('ms-prompt-box');
      if (!s.promptBox) return;
      s.textarea = s.promptBox.querySelector('textarea');
    }
    valueSetter(s).call(s.textarea, '');
  };
  return g => {
    const s = { g };
    return {
      prompt: text => doPrompt(s, text),
      mouse: (input, from, to, blurred, focused, rounds, types) => doMouse(s, input, from, to, blurred, focused, rounds, types),
      key: (input, text, types, target) => doKey(s, input, text, types, target),
      clear: () => doClear(s),
      setStorage: (k, v) => g.localStorage.setItem(k, v),
    };
  };
})()
