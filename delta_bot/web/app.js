/* Panel del bot Delta: lee el estado del bot y envía órdenes. Sin dependencias. */
(() => {
  'use strict';

  const $ = (id) => document.getElementById(id);
  const POLL_MS = 10000;
  const DEMO = window.DeltaDemo && window.DeltaDemo.active;
  // data-remote: la app está alojada aparte (GitHub Pages) y el bot vive en otra dirección
  const REMOTE = document.documentElement.hasAttribute('data-remote');
  const FORCED_DEMO = document.documentElement.hasAttribute('data-demo');

  // ---------- almacenamiento local (puede no existir: modo privado, etc.) ----------
  const store = {
    get(k) { try { return localStorage.getItem(k); } catch (e) { return null; } },
    set(k, v) { try { localStorage.setItem(k, v); } catch (e) { /* sin persistencia */ } },
    del(k) { try { localStorage.removeItem(k); } catch (e) { /* nada */ } },
  };

  // ---------- formato ----------
  const nfCache = {};
  const nf = (d) => (nfCache[d] ||= new Intl.NumberFormat('es-ES', { minimumFractionDigits: d, maximumFractionDigits: d }));
  const pfCache = {};
  const pf = (d) => (pfCache[d] ||= new Intl.NumberFormat('es-ES', { style: 'percent', minimumFractionDigits: d, maximumFractionDigits: d }));
  const isNum = (x) => typeof x === 'number' && Number.isFinite(x);
  const sign = (x) => (x > 0 ? '+' : x < 0 ? '−' : '');
  const usd = (x, d = 2) => (isNum(x) ? `${nf(d).format(x)} USD` : '—');
  const signedUsd = (x, d = 2) => (isNum(x) ? `${sign(x)}${nf(d).format(Math.abs(x))} USD` : '—');
  const pct = (x, d = 1) => (isNum(x) ? pf(d).format(x) : '—');
  const signedPct = (x, d = 2) => (isNum(x) ? `${sign(x)}${pf(d).format(Math.abs(x))}` : '—');
  const clockTime = (t) => new Date(t * 1000).toLocaleTimeString('es-ES', { hour: '2-digit', minute: '2-digit' });
  const dateTime = (t) => new Date(t).toLocaleString('es-ES', { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' });

  function ago(sec) {
    if (sec < 60) return 'hace unos segundos';
    const m = Math.round(sec / 60);
    if (m < 60) return `hace ${m} min`;
    const h = Math.floor(m / 60);
    if (h < 48) return `hace ${h} h`;
    return `hace ${Math.floor(h / 24)} días`;
  }
  function heldFor(sec) {
    const h = Math.floor(sec / 3600);
    if (h < 1) return `${Math.max(1, Math.round(sec / 60))} min`;
    if (h < 48) return `${h} h`;
    return `${Math.floor(h / 24)} d ${h % 24} h`;
  }
  const capitalize = (s) => (s ? s[0].toUpperCase() + s.slice(1) : s);

  // ---------- DOM sin innerHTML (todo el texto va como texto) ----------
  function h(tag, props, ...children) {
    const el = document.createElement(tag);
    if (props) {
      for (const [k, v] of Object.entries(props)) {
        if (v == null || v === false) continue;
        if (k === 'class') el.className = v;
        else if (k === 'style') Object.assign(el.style, v);
        else if (k === 'dataset') Object.assign(el.dataset, v);
        else el.setAttribute(k, v === true ? '' : v);
      }
    }
    for (const c of children.flat()) {
      if (c == null || c === false) continue;
      el.append(c.nodeType ? c : document.createTextNode(String(c)));
    }
    return el;
  }
  const SVG = 'http://www.w3.org/2000/svg';
  function s(tag, attrs) {
    const el = document.createElementNS(SVG, tag);
    for (const [k, v] of Object.entries(attrs || {})) el.setAttribute(k, v);
    return el;
  }

  // ---------- API ----------
  // Acepta "mi-servidor.ts.net" o "https://mi-servidor.ts.net/"; devuelve null si no vale.
  function normalizeUrl(raw) {
    let v = (raw || '').trim();
    if (!v) return null;
    if (!/^https?:\/\//i.test(v)) v = `https://${v}`;
    let u;
    try { u = new URL(v); } catch (e) { return null; }
    const local = ['localhost', '127.0.0.1', '[::1]'].includes(u.hostname);
    if (u.protocol !== 'https:' && !(u.protocol === 'http:' && local)) return null;
    return (u.origin + u.pathname).replace(/\/+$/, '');
  }

  class Api {
    constructor(token, base) { this.token = token; this.base = base || ''; }
    async req(path, opts = {}) {
      let res;
      try {
        res = await fetch(this.base ? `${this.base}/${path}` : path, {
          ...opts,
          cache: 'no-store',
          headers: { Authorization: `Bearer ${this.token}`, 'Content-Type': 'application/json' },
        });
      } catch (e) {
        throw Object.assign(new Error('No hay conexión con el bot'), { network: true });
      }
      let data = null;
      try { data = await res.json(); } catch (e) { /* respuesta vacía */ }
      if (res.status === 401) throw Object.assign(new Error('Token incorrecto'), { auth: true });
      if (!res.ok) throw new Error((data && data.error) || `Error ${res.status}`);
      return data;
    }
    status() { return this.req('api/status'); }
    equity(range) { return this.req(`api/equity?range=${encodeURIComponent(range)}`); }
    events() { return this.req('api/events'); }
    post(action, body) { return this.req(`api/${action}`, { method: 'POST', body: JSON.stringify(body || {}) }); }
  }

  const state = { api: null, snap: null, range: '7d', points: [], lastOk: 0, lastEquity: 0, timer: null, busy: false };

  // ---------- acceso ----------
  if (REMOTE) {
    $('url-row').hidden = false;
    $('bot-url').required = true;
    $('bot-url').value = store.get('delta_url') || '';
    $('demo-link').hidden = false;
    $('login-help').textContent = 'Escribe la dirección de tu bot (la que te da Tailscale) y el token que aparece '
      + 'en la consola al arrancar el panel. El token también está en panel_token.txt.';
  }

  function showLogin(message) {
    $('app').hidden = true;
    $('login').hidden = false;
    const err = $('login-error');
    err.hidden = !message;
    err.textContent = message || '';
    (REMOTE && !$('bot-url').value ? $('bot-url') : $('token')).focus();
  }

  $('login-form').addEventListener('submit', async (ev) => {
    ev.preventDefault();
    const token = $('token').value.trim();
    let base = '';
    if (REMOTE) {
      base = normalizeUrl($('bot-url').value);
      if (!base) {
        showLogin('Escribe la dirección completa del bot, por ejemplo https://mi-servidor.tu-red.ts.net. Tiene que ser https.');
        return;
      }
    }
    if (!token) return;
    const btn = ev.submitter || $('login-form').querySelector('button');
    btn.disabled = true;
    try {
      const api = new Api(token, base);
      await api.post('login');
      store.set('delta_token', token);
      if (REMOTE) {
        store.set('delta_url', base);
        $('conn').hidden = false;
        $('conn').textContent = `Conectado a ${new URL(base).host}`;
      }
      state.api = api;
      $('token').value = '';
      showApp();
    } catch (e) {
      if (e.auth) showLogin('Ese token no es el del bot. Cópialo de nuevo de la consola o de panel_token.txt.');
      else if (REMOTE) {
        showLogin(`No se pudo conectar con ${base}. Comprueba que el bot está arrancado con serve y --allow-origin, `
          + 'que Tailscale está activo en este móvil y, si el navegador te pide permiso para acceder a dispositivos de tu red, que lo has aceptado.');
      } else showLogin('No se pudo conectar con el bot. Comprueba que el panel está arrancado y que la dirección es la correcta.');
    } finally {
      btn.disabled = false;
    }
  });

  function logout(message) {
    store.del('delta_token');
    clearInterval(state.timer);
    state.api = null;
    showLogin(message);
  }
  $('logout').addEventListener('click', () => {
    if (DEMO) { location.href = location.pathname; return; }   // salir de la demo
    logout();
  });

  // ---------- ciclo de actualización ----------
  function showApp() {
    $('login').hidden = true;
    $('app').hidden = false;
    refresh(true);
    clearInterval(state.timer);
    state.timer = setInterval(() => { if (document.visibilityState === 'visible') refresh(false); }, POLL_MS);
  }
  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible' && state.api) refresh(false);
  });

  async function refresh(withEquity) {
    if (!state.api) return;
    try {
      const [snap, ev] = await Promise.all([state.api.status(), state.api.events()]);
      state.snap = snap;
      state.lastOk = Date.now();
      state.connError = null;
      render(snap);
      renderEvents(ev.events || []);
      if (withEquity || Date.now() - state.lastEquity > 60000) loadEquity();
    } catch (e) {
      if (e.auth) return logout('El token ya no es válido. Vuelve a conectar.');
      state.connError = e;
      renderStatus(state.snap);
    }
  }

  async function loadEquity() {
    try {
      const data = await state.api.equity(state.range);
      state.points = data.points || [];
      state.lastEquity = Date.now();
      renderChart();
    } catch (e) { /* la próxima vuelta lo reintenta */ }
  }

  // ---------- estado general ----------
  function computeStatus(snap) {
    if (state.connError) return { kind: 'bad', text: 'Sin conexión' };
    if (!snap || !snap.ready) return { kind: '', text: 'Arrancando…' };
    if (snap.halted) return { kind: 'bad', text: 'Detenido' };
    if (snap.last_status === 'blocked') return { kind: 'bad', text: 'Bloqueado' };
    if (snap.consecutive_errors > 0) return { kind: 'bad', text: 'Con errores' };
    const age = snap.now - (snap.last_tick_at || 0);
    if (snap.last_tick_at && age > Math.max(180, 3 * snap.loop_seconds)) return { kind: 'bad', text: 'Sin ciclos' };
    if (snap.paused) return { kind: 'paused', text: 'Entradas en pausa' };
    return { kind: 'ok', text: 'Activo' };
  }

  function renderStatus(snap) {
    const st = computeStatus(snap);
    const btn = $('status');
    btn.dataset.state = st.kind;
    $('status-text').textContent = st.text;

    const banner = $('banner');
    const action = $('banner-action');
    let text = '';
    let warn = false;
    action.hidden = true;
    if (state.connError) {
      warn = true;
      text = state.lastOk
        ? `No hay conexión con el bot. Los datos son de ${ago((Date.now() - state.lastOk) / 1000)}; se reintenta cada 10 segundos.`
        : 'No hay conexión con el bot. Comprueba que el panel está arrancado.';
    } else if (snap && snap.halted) {
      const closing = (snap.positions || []).length > 0;
      text = closing
        ? `Bot detenido (${snap.halt_reason}). Está terminando de cerrar las posiciones.`
        : `Bot detenido: ${snap.halt_reason}. No hay posiciones abiertas.`;
      if (!closing) { action.hidden = false; action.textContent = 'Reactivar bot'; action.dataset.action = 'reset-halt'; }
    } else if (snap && snap.last_status === 'blocked') {
      text = snap.last_error || 'El bot no puede operar con la cuenta en su estado actual.';
    } else if (snap && snap.consecutive_errors > 0) {
      warn = true;
      text = `Falló el último ciclo: ${snap.last_error}. El bot lo reintenta en cada ciclo.`;
    } else if (snap && snap.account_error) {
      warn = true;
      text = `No se pudo leer la cuenta: ${snap.account_error}`;
    }
    banner.hidden = !text;
    banner.classList.toggle('warn', warn);
    $('banner-text').textContent = text;
  }

  // ---------- render principal ----------
  const MODE_LABEL = { paper: 'Simulación', testnet: 'Testnet', live: 'Dinero real' };

  function render(snap) {
    const mode = $('mode');
    mode.textContent = MODE_LABEL[snap.mode] || snap.mode;
    mode.classList.toggle('live', snap.mode === 'live');
    renderStatus(snap);
    renderLevel(snap);
    renderCapital(snap);
    renderPositions(snap);
    renderOpps(snap);

    const pause = $('btn-pause');
    pause.textContent = snap.paused ? 'Reanudar entradas' : 'Pausar entradas';
    pause.disabled = !!snap.halted;
    $('btn-close').disabled = !(snap.positions || []).length || state.busy;
    $('updated').textContent = snap.last_tick_at
      ? `Último ciclo del bot a las ${clockTime(snap.last_tick_at)}`
      : 'El bot aún no ha completado ningún ciclo';
  }

  function renderLevel(snap) {
    const positions = (snap.positions || []).filter((p) => !p.no_data);
    const tol = (snap.limits && snap.limits.delta_tolerance_pct) || 0.02;
    let delta = 0;
    let notional = 0;
    for (const p of positions) {
      delta += p.delta_usd || 0;
      notional += Math.max(p.spot_usd || 0, p.perp_usd || 0);
    }
    const frac = notional > 0 ? delta / notional : 0;
    // las marcas del tubo están justo en la tolerancia; el borde, al triple
    const pos = Math.max(-1, Math.min(1, frac / (3 * tol)));
    $('bubble').style.transform = `translateX(${(pos * 126).toFixed(1)}px)`;

    const off = Math.abs(frac) > tol && Math.abs(delta) > 15;
    $('level').classList.toggle('off', off);
    const el = $('level-text');
    el.textContent = '';
    if (!positions.length) {
      el.append('Sin posiciones abiertas.', h('small', null, snap.paused
        ? 'Todo el capital está en USDC y las entradas están en pausa.'
        : 'Todo el capital está en USDC; el bot espera una oportunidad que pague lo suficiente.'));
    } else if (!off) {
      el.append('Cubierto. Si el precio se mueve, tu capital apenas cambia.',
        h('small', null, `Diferencia entre spot y short: ${signedUsd(delta)}.`));
    } else {
      el.append(`Desequilibrio de ${signedUsd(delta)}.`,
        h('small', null, 'Está fuera de la tolerancia; el bot lo corrige en el próximo ciclo.'));
    }
  }

  function renderCapital(snap) {
    const eq = snap.equity;
    const big = $('equity');
    big.textContent = '';
    if (isNum(eq)) big.append(nf(2).format(eq), h('span', { class: 'unit' }, 'USD'));
    else big.textContent = '—';

    const since = $('since-start');
    const annual = $('annual');
    since.className = '';
    annual.className = '';
    if (isNum(eq) && isNum(snap.initial_equity) && snap.initial_equity > 0) {
      const diff = eq - snap.initial_equity;
      const ret = diff / snap.initial_equity;
      since.textContent = `${signedUsd(diff)} (${signedPct(ret)})`;
      since.className = diff >= 0 ? 'pos' : 'neg';
      const days = (snap.now - snap.started_at) / 86400;
      if (days >= 1) {
        annual.textContent = signedPct(ret * 365 / days, 1);
        annual.className = ret >= 0 ? 'pos' : 'neg';
      } else {
        annual.textContent = 'tras 1 día';
        annual.className = 'muted-val';
      }
    } else {
      since.textContent = '—';
      annual.textContent = '—';
    }
    const fStat = $('funding-stat');
    if (snap.paper) {
      fStat.hidden = false;
      $('funding').textContent = signedUsd(snap.paper.funding);
    } else {
      fStat.hidden = true;
    }

    const peak = snap.peak_equity;
    const maxDd = (snap.limits && snap.limits.max_drawdown_pct) || 0.05;
    const dd = isNum(eq) && peak > 0 ? Math.max(0, 1 - eq / peak) : 0;
    $('dd-text').textContent = `${pct(dd, 1)} de ${pct(maxDd, 0)} permitido`;
    const ratio = Math.min(1, dd / maxDd);
    $('dd-bar').style.width = `${(ratio * 100).toFixed(1)}%`;
    const meter = $('dd-bar').parentElement;
    meter.classList.toggle('warn', ratio >= 0.5 && ratio < 0.8);
    meter.classList.toggle('bad', ratio >= 0.8);
  }

  const STATUS_LABEL = { opening: 'Abriendo…', closing: 'Cerrando…' };

  function renderPositions(snap) {
    const box = $('positions');
    box.textContent = '';
    const list = snap.positions || [];
    const max = (snap.limits && snap.limits.max_positions) || 1;
    $('pos-count').textContent = `${list.length} de ${max}`;
    if (!list.length) {
      const min = snap.limits ? pct(snap.limits.entry_min_apr, 0) : '15 %';
      box.append(h('p', { class: 'empty' }, `Ninguna abierta. El bot abre una cuando el funding estimado supera el ${min} anual.`));
      return;
    }
    const minLiq = (snap.limits && snap.limits.min_liq_distance) || 0.25;
    for (const p of list) {
      if (p.no_data) {
        box.append(h('article', { class: 'position' },
          h('div', { class: 'position-head' }, h('h3', null, p.coin), h('p', null, 'Sin datos de mercado'))));
        continue;
      }
      const held = STATUS_LABEL[p.status] || (p.opened_at ? `Abierta hace ${heldFor(snap.now - p.opened_at)}` : 'Abierta');
      const widest = Math.max(p.spot_usd, p.perp_usd, 1);
      const leg = (cls, label, usdVal) => h('div', { class: `leg ${cls}` },
        h('span', null, label),
        h('div', { class: 'legbar' }, h('span', { style: { width: `${(usdVal / widest * 100).toFixed(1)}%` } })),
        h('b', null, usd(usdVal, 0)));

      const liq = p.liq_distance;
      const scale = 0.6;
      const liqMeter = h('div', { class: 'meter' + (isNum(liq) && liq < minLiq ? ' bad' : isNum(liq) && liq < minLiq * 1.5 ? ' warn' : '') },
        h('span', { style: { width: `${isNum(liq) ? Math.min(100, liq / scale * 100).toFixed(1) : 100}%` } }),
        h('i', { class: 'threshold', style: { left: `${(minLiq / scale * 100).toFixed(1)}%` } }));

      box.append(h('article', { class: 'position' },
        h('div', { class: 'position-head' }, h('h3', null, p.coin), h('p', null, held)),
        h('div', { class: 'legs' },
          leg('short', 'Short perp', p.perp_usd),
          leg('long', `Spot ${p.spot_token}`, p.spot_usd)),
        h('dl', { class: 'position-metrics' },
          h('div', { class: 'metric' },
            h('dt', null, 'Funding ahora'),
            h('dd', { class: p.funding_apr_now >= 0 ? 'pos' : 'neg' }, `${signedPct(p.funding_apr_now, 1)} anual`)),
          h('div', { class: 'metric' },
            h('dt', null, 'Distancia a liquidación'),
            h('dd', null, isNum(liq) ? pct(liq, 0) : 'Sin riesgo'),
            liqMeter))));
    }
  }

  function renderOpps(snap) {
    const ul = $('opps');
    ul.textContent = '';
    const list = snap.opportunities || [];
    const min = snap.limits ? snap.limits.entry_min_apr : null;
    $('opp-sub').textContent = isNum(min) ? `mínimo ${pct(min, 0)} anual` : '';
    const full = (snap.positions || []).length >= ((snap.limits && snap.limits.max_positions) || 1);
    if (!list.length) {
      ul.append(h('li', { class: 'empty' }, 'Se calculan en el primer ciclo del bot.'));
      return;
    }
    for (const o of list) {
      let why;
      if (o.ok) why = full ? 'Cumple, pero no hay hueco libre' : 'Cumple: el bot entrará';
      else why = reasonText((o.reasons && o.reasons[0]) || '');
      ul.append(h('li', null,
        h('span', { class: 'coin' }, o.coin),
        h('span', { class: 'why' + (o.ok ? ' go' : '') }, why),
        h('span', { class: 'apr' }, isNum(o.est_apr) ? pct(o.est_apr, 1) : '—')));
    }
  }

  // Los motivos vienen del bot; los de funding se dicen con palabras porque la cifra ya está al lado.
  function reasonText(r) {
    if (/^funding (estimado|insuficiente)/.test(r)) return 'Paga menos del mínimo';
    if (/7 días/.test(r)) return 'La última semana pagó en negativo';
    if (/deslizamiento/.test(r)) return 'Poca liquidez para el tamaño';
    if (/volumen spot bajo/.test(r)) return 'Poco volumen en spot';
    if (/separados/.test(r)) return 'Spot y perp no cuadran de precio';
    if (/comisiones/.test(r)) return 'Tarda demasiado en cubrir comisiones';
    if (/historial corto/.test(r)) return 'Aún hay poco historial';
    if (/desactualizado/.test(r)) return 'Datos del libro con retraso';
    if (/error de datos/.test(r)) return 'No se pudieron leer los datos';
    return capitalize(r) || 'No cumple';
  }

  function renderEvents(events) {
    const ol = $('events');
    ol.textContent = '';
    if (!events.length) {
      ol.append(h('li', { class: 'empty' }, 'Todavía no hay actividad.'));
      return;
    }
    const today = new Date().toDateString();
    for (const e of events.slice(0, 40)) {
      const d = new Date(e.t * 1000);
      const when = d.toDateString() === today ? clockTime(e.t)
        : d.toLocaleDateString('es-ES', { day: 'numeric', month: 'short' });
      ol.append(h('li', { dataset: { level: e.level } },
        h('time', { datetime: d.toISOString() }, when),
        h('p', null, e.msg)));
    }
  }

  // ---------- gráfica ----------
  const W = 320;
  const H = 140;
  const PAD = 10;

  function renderChart() {
    const svg = $('chart');
    svg.textContent = '';
    const pts = state.points;
    const empty = pts.length < 2;
    $('chart-empty').hidden = !empty;
    svg.style.display = empty ? 'none' : 'block';
    if (empty) { $('chart-readout').textContent = ''; return; }

    const t0 = pts[0][0];
    const t1 = pts[pts.length - 1][0];
    let lo = Infinity;
    let hi = -Infinity;
    for (const [, v] of pts) { lo = Math.min(lo, v); hi = Math.max(hi, v); }
    const span = Math.max(hi - lo, Math.abs(hi) * 0.002, 0.01);
    const x = (t) => ((t - t0) / Math.max(t1 - t0, 1)) * W;
    const y = (v) => H - PAD - ((v - lo) / span) * (H - 2 * PAD);

    const defs = s('defs');
    const grad = s('linearGradient', { id: 'area-fill', x1: 0, y1: 0, x2: 0, y2: 1 });
    grad.append(s('stop', { offset: 0, 'stop-color': '#e9b949', 'stop-opacity': 0.28 }),
      s('stop', { offset: 1, 'stop-color': '#e9b949', 'stop-opacity': 0 }));
    defs.append(grad);
    svg.append(defs);
    for (const f of [0.25, 0.5, 0.75]) {
      const gy = PAD + f * (H - 2 * PAD);
      svg.append(s('line', { x1: 0, x2: W, y1: gy, y2: gy, class: 'grid' }));
    }
    const d = pts.map(([t, v], i) => `${i ? 'L' : 'M'}${x(t).toFixed(2)},${y(v).toFixed(2)}`).join('');
    svg.append(s('path', { d: `${d}L${W},${H}L0,${H}Z`, class: 'area' }));
    svg.append(s('path', { d, class: 'line' }));
    const cursor = s('line', { x1: 0, x2: 0, y1: 0, y2: H, class: 'cursor', visibility: 'hidden' });
    svg.append(cursor);

    const readout = $('chart-readout');
    const idle = () => {
      readout.textContent = '';
      readout.append(h('span', null, 'Mínimo ', h('strong', null, usd(lo))), h('span', null, 'Máximo ', h('strong', null, usd(hi))));
      cursor.setAttribute('visibility', 'hidden');
    };
    idle();
    const onMove = (ev) => {
      const r = svg.getBoundingClientRect();
      const fx = Math.max(0, Math.min(1, (ev.clientX - r.left) / r.width));
      const target = t0 + fx * (t1 - t0);
      let best = pts[0];
      for (const p of pts) if (Math.abs(p[0] - target) < Math.abs(best[0] - target)) best = p;
      const cx = x(best[0]);
      cursor.setAttribute('x1', cx);
      cursor.setAttribute('x2', cx);
      cursor.setAttribute('visibility', 'visible');
      readout.textContent = '';
      readout.append(h('span', null, dateTime(best[0])), h('strong', null, usd(best[1])));
    };
    svg.onpointermove = onMove;
    svg.onpointerdown = onMove;
    svg.onpointerleave = idle;
    svg.onpointercancel = idle;
  }

  for (const b of document.querySelectorAll('.segmented button')) {
    b.addEventListener('click', () => {
      state.range = b.dataset.range;
      for (const o of document.querySelectorAll('.segmented button')) o.setAttribute('aria-selected', String(o === b));
      loadEquity();
    });
  }

  // ---------- acciones ----------
  let toastTimer;
  function toast(msg) {
    const t = $('toast');
    t.textContent = msg;
    t.hidden = false;
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => { t.hidden = true; }, 3200);
  }

  async function act(action, body, okMsg) {
    if (state.busy) return;
    state.busy = true;
    try {
      await state.api.post(action, body);
      toast(okMsg);
      await refresh(false);
      setTimeout(() => refresh(false), 2500);
    } catch (e) {
      if (e.auth) return logout('El token ya no es válido. Vuelve a conectar.');
      toast(`No se pudo: ${e.message}`);
    } finally {
      state.busy = false;
    }
  }

  $('btn-pause').addEventListener('click', () => {
    const paused = state.snap && state.snap.paused;
    act(paused ? 'resume' : 'pause', null, paused ? 'Entradas reanudadas' : 'Entradas en pausa');
  });

  const dialog = $('confirm');
  $('btn-close').addEventListener('click', () => {
    const live = state.snap && state.snap.mode === 'live';
    $('confirm-text').textContent = 'Se vende el spot y se cierra el short de cada posición. Después el bot queda en pausa '
      + 'y no abre nada nuevo hasta que reanudes las entradas.' + (live ? ' Esto opera con dinero real.' : '');
    if (typeof dialog.showModal === 'function') dialog.showModal();
    else if (window.confirm('¿Cerrar todas las posiciones?')) closeAll();
  });
  dialog.addEventListener('close', () => { if (dialog.returnValue === 'ok') closeAll(); });
  function closeAll() { act('close-all', { confirm: true }, 'Cerrando todas las posiciones'); }

  $('banner-action').addEventListener('click', (ev) => {
    if (ev.currentTarget.dataset.action === 'reset-halt') act('reset-halt', null, 'Bot reactivado');
  });
  $('status').addEventListener('click', () => refresh(true));

  // ---------- instalación ----------
  let installEvent = null;
  window.addEventListener('beforeinstallprompt', (e) => {
    e.preventDefault();
    installEvent = e;
    $('install').hidden = false;
  });
  $('install').addEventListener('click', async () => {
    if (!installEvent) return;
    installEvent.prompt();
    await installEvent.userChoice.catch(() => null);
    installEvent = null;
    $('install').hidden = true;
  });
  window.addEventListener('appinstalled', () => { $('install').hidden = true; });

  if ('serviceWorker' in navigator && !FORCED_DEMO) {
    navigator.serviceWorker.register('sw.js').catch(() => { /* sin modo sin conexión */ });
  }

  // ---------- arranque ----------
  if (DEMO) {
    state.api = window.DeltaDemo.createApi();
    $('logout').textContent = 'Salir de la demo';
    $('logout').hidden = FORCED_DEMO;
    $('conn').hidden = false;
    $('conn').textContent = 'Datos de ejemplo: no hay ningún bot conectado.';
    showApp();
  } else {
    const tok = store.get('delta_token');
    const base = REMOTE ? normalizeUrl(store.get('delta_url')) : '';
    if (REMOTE && base) { $('conn').hidden = false; $('conn').textContent = `Conectado a ${new URL(base).host}`; }
    if (tok && (!REMOTE || base)) { state.api = new Api(tok, base); showApp(); } else showLogin();
  }
})();
