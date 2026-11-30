/* Modo demo: datos de ejemplo para ver la app sin bot. Se activa con ?demo en la dirección. */
(() => {
  'use strict';
  const active = new URLSearchParams(location.search).has('demo')
    || document.documentElement.hasAttribute('data-demo');

  function rng(seed) {   // pseudoaleatorio con semilla: la demo siempre se ve igual
    return () => {
      seed |= 0; seed = (seed + 0x6D2B79F5) | 0;
      let t = Math.imul(seed ^ (seed >>> 15), 1 | seed);
      t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
      return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
    };
  }

  function createApi() {
    const now = () => Date.now() / 1000;
    const start = now() - 30 * 86400;
    const rand = rng(7);
    const curve = [];
    let eq = 1000;
    for (let i = 0; i <= 30 * 24; i++) {
      const quiet = i > 200 && i < 330;   // unos días sin oportunidades
      eq += quiet ? 0 : 1000 * (0.22 + rand() * 0.25) / 8760 * (2 / 3);
      if (i === 40 || i === 360) eq -= 1.6;   // comisiones de entrada
      curve.push([(start + i * 3600) * 1000, eq + (rand() - 0.5) * 0.25]);
    }
    const st = {
      paused: false,
      halted: false,
      positions: [{
        coin: 'HYPE', status: 'open', opened_at: now() - 31 * 3600, spot_token: 'HYPE',
        spot_qty: 16.12, perp_szi: -16.11, spot_usd: 652.4, perp_usd: 652.0, delta_usd: 0.4,
        mark_px: 40.47, funding_apr_now: 0.342, est_apr: 0.318, liq_px: 57.9, liq_distance: 0.431, basis: 0.0004,
      }],
      events: [
        [now() - 31 * 3600 - 40, 'event', 'Abriendo HYPE: 652 USD por pata · funding estimado 31.8% anual (21.2% sobre capital) · comisiones cubiertas en 34 h'],
        [now() - 31 * 3600, 'event', 'HYPE abierta: 16.12 HYPE en spot, short -16.11 en perps (delta +0.40 USD)'],
        [now() - 9 * 3600, 'warn', 'HYPE: liquidación a 23.8 % del precio; protegiendo el margen'],
        [now() - 9 * 3600 + 20, 'warn', 'HYPE: posición reducida un 25 %; liquidación ahora a 61.0 %'],
        [now() - 3 * 3600, 'info', 'HYPE: delta corregido de +18.20 a +0.40 USD'],
      ],
    };
    const ev = (level, msg) => st.events.push([now(), level, msg]);

    function snapshot() {
      const t = now();
      const p = st.positions;
      const wobble = Math.sin(t / 40) * 3;
      if (p[0]) p[0].delta_usd = 0.4 + wobble;
      const equity = curve[curve.length - 1][1] + (p.length ? (t - curve[curve.length - 1][0] / 1000) / 3600 * 0.024 : 0);
      return {
        ready: true, mode: 'paper', now: t, halted: st.halted, halt_reason: st.halted ? 'parado con el archivo STOP' : null,
        paused: st.paused, last_tick_at: t - 12, last_status: 'ok', last_error: null, consecutive_errors: 0,
        loop_seconds: 60, started_at: start, initial_equity: 1000, peak_equity: Math.max(...curve.map((c) => c[1]), equity),
        equity,
        limits: { capital_usd: 1000, max_positions: 1, perp_leverage: 2, max_drawdown_pct: 0.05,
          min_liq_distance: 0.25, delta_tolerance_pct: 0.02, entry_min_apr: 0.15 },
        balances: { usdc_spot: 1.2, perp_value: 362.1, perp_free: 35.9 },
        positions: p,
        opportunities: [
          { coin: 'SOL', ok: true, reasons: [], est_apr: 0.214, capital_apr: 0.143, breakeven_hours: 31 },
          { coin: 'ETH', ok: false, reasons: ['funding estimado 11.2% < 15%'], est_apr: 0.112 },
          { coin: 'BTC', ok: false, reasons: ['funding estimado 8.8% < 15%'], est_apr: 0.088 },
        ],
        paper: { funding: 41.37, fees: 6.12, liquidations: 0 },
      };
    }

    const wait = (ms) => new Promise((r) => setTimeout(r, ms));
    return {
      async status() { await wait(120); return snapshot(); },
      async events() {
        await wait(60);
        return { events: st.events.slice().reverse().map(([t, level, msg]) => ({ t, level, msg })) };
      },
      async equity(range) {
        await wait(80);
        const span = { '24h': 86400, '7d': 7 * 86400, '30d': 30 * 86400 }[range] || 7 * 86400;
        const since = (now() - span) * 1000;
        return { points: curve.filter((c) => c[0] >= since) };
      },
      async post(action) {
        await wait(250);
        if (action === 'pause') { st.paused = true; ev('event', 'Entradas en pausa: el bot gestiona lo abierto pero no abre nada nuevo'); }
        if (action === 'resume') { st.paused = false; ev('event', 'Entradas reanudadas'); }
        if (action === 'close-all') {
          st.paused = true;
          ev('event', 'Cerrando HYPE: cierre desde el panel');
          st.positions = [];
          ev('event', 'HYPE cerrada tras 31.0 h (cierre desde el panel)');
        }
        if (action === 'reset-halt') { st.halted = false; ev('event', 'Bot reactivado'); }
        return { ok: true };
      },
    };
  }

  window.DeltaDemo = { active, createApi };
})();
