// CogniMap Present — presentation-only hotkeys (Profile "Presentation" only).
// Real flow untouched: module stays inert unless the profile name matches.
// Keys (when not typing): 1 Materials, 2 L1-2, 3 L3, 4 L4, 5 L5, 0/R reset.
(function () {
  let SID = '', UID = 0, active = false;

  function q() { return '?user_id=' + encodeURIComponent(UID); }

  async function post(path, body) {
    const r = await fetch(path + q(), {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body || {})
    });
    const t = await r.text();
    let j = {};
    try { j = JSON.parse(t); } catch (e) { j = { detail: t }; }
    if (!r.ok) throw new Error((j.detail || ('HTTP ' + r.status)).slice(0, 300));
    return j;
  }

  async function jump(stage) {
    try {
      await post('/api/sessions/' + SID + '/present/jump', { stage });
      location.reload();
    } catch (e) { alert(e.message); }
  }

  async function reset() {
    try {
      await post('/api/sessions/' + SID + '/present/reset', {});
      location.reload();
    } catch (e) { alert(e.message); }
  }

  function isTyping(ev) {
    const t = ev.target;
    if (!t) return false;
    const tag = (t.tagName || '').toLowerCase();
    if (tag === 'input' || tag === 'textarea' || tag === 'select') return true;
    try { if (t.isContentEditable) return true; } catch (e) {}
    return false;
  }

  function toolbar() {
    if (document.getElementById('presentBar')) return;
    const bar = document.createElement('div');
    bar.id = 'presentBar';
    bar.title = 'Presentation only: 1-5 jump stage, 0/R reset Live Demo';
    bar.style.cssText = 'position:fixed;right:12px;bottom:12px;z-index:120;display:flex;gap:6px;'
      + 'background:rgba(17,24,39,.92);border:1px solid #374151;border-radius:10px;padding:6px 8px;';
    const items = [
      ['1', 'steps1-2', '1 Mat'], ['2', 'L1-2', '2 L1-2'], ['3', 'L3', '3 L3'],
      ['4', 'L4', '4 L4'], ['5', 'L5', '5 L5'], ['R', 'reset', 'Reset']
    ];
    items.forEach(([key, stage, label]) => {
      const b = document.createElement('button');
      b.textContent = label;
      b.title = key === 'R' ? 'Reset (0/R)' : ('Jump ' + stage + ' (' + key + ')');
      b.style.cssText = 'font-size:11px;padding:4px 8px;border-radius:6px;border:1px solid #4b5563;'
        + 'background:#1f2937;color:#e5e7eb;cursor:pointer;';
      b.onclick = () => (stage === 'reset' ? reset() : jump(stage));
      bar.appendChild(b);
    });
    document.body.appendChild(bar);
  }

  window.CogniMapPresent = {
    init: function (sessionId, userId) {
      SID = sessionId; UID = userId;
      fetch('/api/users').then(r => r.json()).then(users => {
        const me = (users || []).find(u => String(u.id) === String(UID));
        if (!me || me.name !== 'Presentation') return;
        active = true;
        toolbar();
        document.addEventListener('keydown', (ev) => {
          if (!active) return;
          if (ev.ctrlKey || ev.metaKey || ev.altKey) return;
          if (isTyping(ev)) return;
          const k = (ev.key || '').toLowerCase();
          const map = { '1': 'steps1-2', '2': 'L1-2', '3': 'L3', '4': 'L4', '5': 'L5' };
          if (map[k]) { ev.preventDefault(); jump(map[k]); }
          else if (k === '0' || k === 'r') { ev.preventDefault(); reset(); }
        });
      }).catch(() => {});
    }
  };
})();
