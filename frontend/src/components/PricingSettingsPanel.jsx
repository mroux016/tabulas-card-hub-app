const getReact = () => (typeof window !== 'undefined' && window.React ? window.React : React);

function resolveApiBase(overrideBase) {
  if (overrideBase) return overrideBase;
  if (typeof window !== 'undefined' && window.NODE_API_BASE) return window.NODE_API_BASE;
  const origin = (
    typeof window !== 'undefined' &&
    window.location &&
    window.location.origin &&
    !window.location.origin.startsWith('file://') &&
    window.location.origin !== 'null'
  )
    ? window.location.origin
    : 'http://localhost:5000';
  return `${origin}/api`;
}

function safeNum(val, fallback = 0) {
  const n = parseFloat(String(val ?? '').replace(/[^0-9.\-]/g, ''));
  return Number.isFinite(n) ? n : fallback;
}

export function PricingSettingsPanel({ skin = {}, pushNotification, apiBase }) {
  const R = getReact();
  const { useState, useEffect, useCallback, useRef } = R;
  const baseApi = resolveApiBase(apiBase);

  // ALL hooks hoisted unconditionally at top of component (prevents React #310)
  const [policy, setPolicy] = useState(null);
  const [preview, setPreview] = useState(null);
  const [portfolioFloor, setPortfolioFloor] = useState(null);
  const [v2Quotas, setV2Quotas] = useState(null);
  const [saving, setSaving] = useState(false);
  const [resettingCircuit, setResettingCircuit] = useState(false);
  const [comcFeeds, setComcFeeds] = useState([]);
  const [comcSummary, setComcSummary] = useState({ sets: [], total_cards_cached: 0 });
  const [comcUrlInput, setComcUrlInput] = useState('');
  const [comcSetInput, setComcSetInput] = useState('');
  const [comcBusy, setComcBusy] = useState(false);
  const [comcSyncBusy, setComcSyncBusy] = useState(false);
  const [comcDiscoverBusy, setComcDiscoverBusy] = useState(false);
  const [comcDragOver, setComcDragOver] = useState(false);
  const comcFileRef = useRef(null);
  const comcDiscoverInFlightRef = useRef(false);
  const comcSyncInFlightRef = useRef(false);
  const [calcParams, setCalcParams] = useState({
    unit_price: '2.50',
    card_count: '3',
    platform: 'collx',
    buyer_pays_shipping: true,
  });

  const notify = useCallback((...args) => {
    if (typeof pushNotification === 'function') pushNotification(...args);
  }, [pushNotification]);

  const loadV2Telemetry = useCallback(() => {
    fetch(`${baseApi}/valuation/v2/portfolio-floor-summary?marketplace=ebay`)
      .then((r) => r.json())
      .then((res) => { if (res && (res.ok || res.success)) setPortfolioFloor(res); })
      .catch(() => {});
    fetch(`${baseApi}/valuation/v2/quotas`)
      .then((r) => r.json())
      .then((res) => { if (res && (res.ok || res.success)) setV2Quotas(res); })
      .catch(() => {});
    fetch(`${baseApi}/valuation/comc-feeds`)
      .then((r) => r.json())
      .then((res) => {
        if (res && (res.ok || res.success)) {
          setComcFeeds(Array.isArray(res.feeds) ? res.feeds : []);
          if (res.summary) setComcSummary(res.summary);
        }
      })
      .catch(() => {});
  }, [baseApi]);

  const loadPolicy = useCallback(() => {
    fetch(`${baseApi}/valuation/policy`)
      .then((r) => r.json())
      .then((res) => {
        if (res && (res.ok || res.success) && res.policy) {
          setPolicy(res.policy);
          if (res.preview) setPreview(res.preview);
        }
      })
      .catch(() => {});
    loadV2Telemetry();
  }, [baseApi, loadV2Telemetry]);

  useEffect(() => {
    loadPolicy();
  }, [loadPolicy]);

  const runLivePreview = useCallback((candPolicy, nextCalc) => {
    if (!candPolicy) return;
    fetch(`${baseApi}/valuation/policy`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        preview_only: true,
        policy: candPolicy,
        preview_params: {
          unit_price: parseFloat(nextCalc.unit_price) || 0,
          card_count: Math.max(1, parseInt(nextCalc.card_count, 10) || 1),
          platform: nextCalc.platform,
          buyer_pays_shipping: Boolean(nextCalc.buyer_pays_shipping),
        },
      }),
    })
      .then((r) => r.json())
      .then((res) => {
        if (res?.preview) setPreview(res.preview);
      })
      .catch(() => {});
  }, [baseApi]);

  if (!policy) {
    return (
      <div className={`lg:col-span-12 ${skin.cardBg || 'bg-slate-900'} border border-indigo-500/35 rounded-2xl p-4 text-xs text-slate-400`}>
        Loading Storefront Pricing, Shipping, Cache TTL &amp; Bundle Policy...
      </div>
    );
  }

  const patchNested = (section, key, val) => {
    setPolicy((prev) => ({
      ...prev,
      [section]: { ...(prev[section] || {}), [key]: val },
    }));
  };

  const patchBundleTier = (idx, field, val) => {
    setPolicy((prev) => {
      const tiers = Array.isArray(prev.bundles_and_fees?.bundle_tiers)
        ? prev.bundles_and_fees.bundle_tiers.map((t, i) => (i === idx ? { ...t, [field]: val } : t))
        : [];
      return {
        ...prev,
        bundles_and_fees: { ...(prev.bundles_and_fees || {}), bundle_tiers: tiers },
      };
    });
  };

  const handleSavePolicy = () => {
    setSaving(true);
    fetch(`${baseApi}/valuation/policy`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        policy,
        preview_params: {
          unit_price: parseFloat(calcParams.unit_price) || 0,
          card_count: Math.max(1, parseInt(calcParams.card_count, 10) || 1),
          platform: calcParams.platform,
          buyer_pays_shipping: Boolean(calcParams.buyer_pays_shipping),
        },
      }),
    })
      .then((r) => r.json())
      .then((res) => {
        if (res && (res.ok || res.success) && res.policy) {
          setPolicy(res.policy);
          if (res.preview) setPreview(res.preview);
          loadV2Telemetry();
          notify('Storefront Policy Saved', 'Updated dual pricing floors, cache TTLs, shipping tiers, bundle discounts & Valuation v2 controls.', 'Valuation', 'success', { toastOnly: true });
        } else {
          notify('Policy Save Failed', res?.error || 'Could not save policy.', 'Valuation', 'error');
        }
      })
      .catch((e) => notify('Policy Error', e.message, 'Valuation', 'error'))
      .finally(() => setSaving(false));
  };

  const mf = policy.marketplace_floors || {};
  const inf = policy.intrinsic_floors || {};
  const ttl = policy.cache_ttl || {};
  const shp = policy.shipping || {};
  const bf = policy.bundles_and_fees || {};
  const v2 = policy.valuation_v2 || {};
  const dp = policy.dynamic_portfolio_floor || {};
  const sq = policy.slabsquatch_automation || {};
  const comcPol = policy.comc_rss || {};
  const comcShipFees = comcPol.embedded_shipping_fees || {};
  const tiers = Array.isArray(bf.bundle_tiers) ? bf.bundle_tiers : [];
  const activePrev = preview?.active || {};
  const pfSum = portfolioFloor?.summary || {};
  const aiBud = v2Quotas?.ai_budget || {};
  const billingCircuitOpen = Boolean(v2Quotas?.billing_circuit_open || aiBud?.billing_circuit_open);
  const billingCircuitReason = v2Quotas?.billing_circuit_reason || aiBud?.billing_circuit_reason || '';

  const handleResetBillingCircuit = () => {
    setResettingCircuit(true);
    fetch(`${baseApi}/valuation/ai-reset-circuit`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ provider: 'gemini' }),
    })
      .then((r) => r.json())
      .then((res) => {
        if (res && (res.ok || res.success)) {
          loadV2Telemetry();
          notify('Circuit Breaker Reset', 'Gemini API HTTP 402 circuit-breaker cleared for this session.', 'Valuation', 'success', { toastOnly: true });
        } else {
          notify('Reset Failed', res?.error || 'Could not reset circuit breaker.', 'Valuation', 'error');
        }
      })
      .catch((e) => notify('Reset Error', e.message, 'Valuation', 'error'))
      .finally(() => setResettingCircuit(false));
  };

  const patchComcShipFee = (feeKey, val) => {
    setPolicy((prev) => ({
      ...prev,
      comc_rss: {
        ...(prev.comc_rss || {}),
        embedded_shipping_fees: {
          ...((prev.comc_rss || {}).embedded_shipping_fees || {}),
          [feeKey]: val,
        },
      },
    }));
  };

  const handleAddComcFeed = () => {
    const rawUrl = comcUrlInput.trim();
    if (!rawUrl) return;
    setComcBusy(true);
    fetch(`${baseApi}/valuation/comc-feeds`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ url: rawUrl, set_name: comcSetInput.trim() }),
    })
      .then((r) => r.json())
      .then((res) => {
        if (res && (res.ok || res.success)) {
          setComcUrlInput('');
          setComcSetInput('');
          setComcFeeds(Array.isArray(res.feeds) ? res.feeds : []);
          if (res.summary) setComcSummary(res.summary);
          notify('COMC Feed Added', `Registered ${res.feed?.set_name || 'COMC RSS feed'}.`, 'Valuation', 'success', { toastOnly: true });
        } else {
          notify('COMC Feed Error', res?.error || 'Could not add COMC feed.', 'Valuation', 'error');
        }
      })
      .catch((e) => notify('COMC Feed Error', e.message, 'Valuation', 'error'))
      .finally(() => setComcBusy(false));
  };

  const handleDeleteComcFeed = (feedId) => {
    if (!feedId) return;
    fetch(`${baseApi}/valuation/comc-feeds/${encodeURIComponent(feedId)}`, { method: 'DELETE' })
      .then((r) => r.json())
      .then((res) => {
        if (res && (res.ok || res.success)) {
          setComcFeeds(Array.isArray(res.feeds) ? res.feeds : []);
          if (res.summary) setComcSummary(res.summary);
        }
      })
      .catch(() => {});
  };

  const handleDiscoverComcFeeds = () => {
    if (comcDiscoverInFlightRef.current || comcDiscoverBusy) return;
    comcDiscoverInFlightRef.current = true;
    setComcDiscoverBusy(true);
    fetch(`${baseApi}/valuation/comc-feeds/discover`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ force: false }),
    })
      .then((r) => r.json().then((res) => ({ status: r.status, res })))
      .then(({ status, res }) => {
        if (status === 409 || res?.already_running || res?.alreadyRunning) {
          notify('COMC Discovery Already Running', res?.message || 'COMC auto-discovery is already running.', 'Valuation', 'info', { toastOnly: true });
        } else if (res && (res.ok || res.success)) {
          setComcFeeds(Array.isArray(res.feeds) ? res.feeds : []);
          if (res.summary) setComcSummary(res.summary);
          notify(
            'COMC Auto-Discovery Complete',
            `Active: ${res.discovered_active || 0} • Awaiting Checklist: ${res.awaiting_checklist || 0} • Awaiting COMC: ${res.awaiting_comc_listing || 0}`,
            'Valuation',
            'success',
            { toastOnly: true }
          );
        } else {
          notify('COMC Discovery Error', res?.error || 'COMC auto-discovery failed.', 'Valuation', 'error');
        }
      })
      .catch((e) => notify('COMC Discovery Error', e.message, 'Valuation', 'error'))
      .finally(() => {
        comcDiscoverInFlightRef.current = false;
        setComcDiscoverBusy(false);
      });
  };

  const handleSyncComcFeeds = () => {
    if (comcSyncInFlightRef.current || comcSyncBusy) return;
    comcSyncInFlightRef.current = true;
    setComcSyncBusy(true);
    fetch(`${baseApi}/valuation/comc-feeds/sync`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ force: false }),
    })
      .then((r) => r.json().then((res) => ({ status: r.status, res })))
      .then(({ status, res }) => {
        if (status === 409 || res?.already_running || res?.alreadyRunning) {
          notify('COMC Sync Already Running', res?.message || 'COMC RSS sync is already running.', 'Valuation', 'info', { toastOnly: true });
        } else if (res && (res.ok || res.success)) {
          setComcFeeds(Array.isArray(res.feeds) ? res.feeds : []);
          if (res.summary) setComcSummary(res.summary);
          const syncedN = Number(res.feeds_synced || 0);
          const totalN = Number(res.feeds_total || 0);
          const skippedN = Number(res.feeds_skipped || 0);
          const failedN = Number(res.feeds_failed || 0);
          const upsertedN = Number(res.total_upserted || 0);
          const notes = [];
          if (skippedN > 0) notes.push(`${skippedN} fresh/TTL skipped`);
          if (failedN > 0) notes.push(`${failedN} failed`);
          const fallbackMsg = `Synced ${syncedN}/${totalN} feed(s)${notes.length ? ` (${notes.join(', ')})` : ''}, upserted ${upsertedN} floor(s).`;
          const toastMsg = String(res.message || fallbackMsg);
          const toastSev = failedN > 0 ? 'warning' : (syncedN === 0 && skippedN > 0 ? 'info' : 'success');
          const toastTitle = failedN > 0
            ? 'COMC RSS Sync (With Errors)'
            : (syncedN === 0 && skippedN > 0 ? 'COMC Feeds Up to Date' : 'COMC RSS Synced');
          notify(toastTitle, toastMsg, 'Valuation', toastSev, { toastOnly: true });
        } else {
          notify('COMC Sync Error', res?.error || 'COMC RSS sync failed.', 'Valuation', 'error');
        }
      })
      .catch((e) => notify('COMC Sync Error', e.message, 'Valuation', 'error'))
      .finally(() => {
        comcSyncInFlightRef.current = false;
        setComcSyncBusy(false);
      });
  };

  const handleComcFileUpload = (file) => {
    if (!file) return;
    setComcBusy(true);
    const reader = new FileReader();
    reader.onload = () => {
      const text = typeof reader.result === 'string' ? reader.result : '';
      fetch(`${baseApi}/valuation/comc-feeds/upload`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          filename: file.name,
          set_name: comcSetInput.trim(),
          xml: text,
        }),
      })
        .then((r) => r.json())
        .then((res) => {
          if (res && (res.ok || res.success)) {
            if (res.summary) setComcSummary(res.summary);
            notify('COMC RSS Uploaded', `Parsed ${res.parsed_count || 0} card floor(s) from ${file.name}.`, 'Valuation', 'success', { toastOnly: true });
          } else {
            notify('COMC Upload Error', res?.error || 'Could not parse COMC RSS file.', 'Valuation', 'error');
          }
        })
        .catch((e) => notify('COMC Upload Error', e.message, 'Valuation', 'error'))
        .finally(() => setComcBusy(false));
    };
    reader.readAsText(file);
  };

  return (
    <div className={`lg:col-span-12 ${skin.cardBg || 'bg-slate-900'} border border-indigo-500/40 rounded-2xl p-4 space-y-4`}>
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <div className="text-sm font-extrabold text-indigo-300 flex items-center gap-2">
            <span>🏪</span>
            <span>Storefront Pricing, Shipping, Cache TTL &amp; Bundle Policy</span>
          </div>
          <p className="text-xs text-slate-400 mt-0.5">
            Dual-price 55th/80th percentiles, CollX ($0.99) &amp; eBay ($1.25) listing floors, 3d/7d/30d cache TTLs, PWE vs. Ground Advantage postage, and live Net Pocket Profit preview.
          </p>
        </div>
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={() => runLivePreview(policy, calcParams)}
            className="px-3 py-1.5 rounded-xl bg-slate-900 hover:bg-slate-800 border border-slate-700 text-xs font-semibold text-sky-300"
          >
            🧮 Recalculate Preview
          </button>
          <button
            type="button"
            disabled={saving}
            onClick={handleSavePolicy}
            className={`px-3.5 py-1.5 rounded-xl font-bold text-xs ${skin.accentBtn || 'bg-sky-600 hover:bg-sky-500 text-white'} disabled:opacity-50`}
          >
            {saving ? '⏳ Saving...' : '💾 Save Pricing Policy'}
          </button>
        </div>
      </div>

      <div className="grid grid-cols-1 lg:grid-cols-4 gap-3 text-xs">
        {/* 1. LISTING & INTRINSIC FLOORS */}
        <div className="bg-slate-950/85 border border-slate-800 rounded-xl p-3 space-y-2">
          <div className="font-bold text-emerald-300">💲 Listing &amp; Intrinsic Floors</div>
          <div className="grid grid-cols-2 gap-2">
            <label className="block">
              <span className="text-[10px] text-slate-400">CollX Floor ($)</span>
              <input type="number" step="0.05" value={mf.collx ?? 0.99} onChange={(e) => patchNested('marketplace_floors', 'collx', parseFloat(e.target.value) || 0)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono" />
            </label>
            <label className="block">
              <span className="text-[10px] text-slate-400">eBay Floor ($)</span>
              <input type="number" step="0.05" value={mf.ebay ?? 1.25} onChange={(e) => patchNested('marketplace_floors', 'ebay', parseFloat(e.target.value) || 0)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono" />
            </label>
            <label className="block">
              <span className="text-[10px] text-slate-400">Base Common ($)</span>
              <input type="number" step="0.05" value={inf.base_common ?? 0.20} onChange={(e) => patchNested('intrinsic_floors', 'base_common', parseFloat(e.target.value) || 0)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono" />
            </label>
            <label className="block">
              <span className="text-[10px] text-slate-400">RC / Insert ($)</span>
              <input type="number" step="0.05" value={inf.rc_star_insert ?? 0.50} onChange={(e) => patchNested('intrinsic_floors', 'rc_star_insert', parseFloat(e.target.value) || 0)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono" />
            </label>
            <label className="block">
              <span className="text-[10px] text-slate-400">Parallel ($)</span>
              <input type="number" step="0.05" value={inf.parallel ?? 0.75} onChange={(e) => patchNested('intrinsic_floors', 'parallel', parseFloat(e.target.value) || 0)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono" />
            </label>
            <label className="block">
              <span className="text-[10px] text-slate-400">Numbered ($)</span>
              <input type="number" step="0.10" value={inf.serial_numbered ?? 1.50} onChange={(e) => patchNested('intrinsic_floors', 'serial_numbered', parseFloat(e.target.value) || 0)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono" />
            </label>
          </div>
        </div>

        {/* 2. 3-TIER CACHE TTL */}
        <div className="bg-slate-950/85 border border-slate-800 rounded-xl p-3 space-y-2">
          <div className="font-bold text-orange-300">⏱️ 3-Tier Cache TTL</div>
          <div className="grid grid-cols-2 gap-2">
            <label className="block">
              <span className="text-[10px] text-slate-400">🔥 Hot Release (d)</span>
              <input type="number" min="1" value={ttl.hot_days ?? 3} onChange={(e) => patchNested('cache_ttl', 'hot_days', parseInt(e.target.value, 10) || 3)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono" />
            </label>
            <label className="block">
              <span className="text-[10px] text-slate-400">⚡ Active (d)</span>
              <input type="number" min="1" value={ttl.active_days ?? 7} onChange={(e) => patchNested('cache_ttl', 'active_days', parseInt(e.target.value, 10) || 7)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono" />
            </label>
            <label className="block">
              <span className="text-[10px] text-slate-400">🛡️ Stable (d)</span>
              <input type="number" min="1" value={ttl.stable_days ?? 30} onChange={(e) => patchNested('cache_ttl', 'stable_days', parseInt(e.target.value, 10) || 30)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono" />
            </label>
            <label className="block">
              <span className="text-[10px] text-slate-400">Active Val (&ge;$)</span>
              <input type="number" step="0.50" value={ttl.active_value_threshold ?? 5.0} onChange={(e) => patchNested('cache_ttl', 'active_value_threshold', parseFloat(e.target.value) || 5.0)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono" />
            </label>
          </div>
          <div className="text-[10.5px] text-slate-400 pt-1">
            Current release RCs/parallels refresh every {ttl.hot_days ?? 3}d; stable base &amp; vintage stay cached {ttl.stable_days ?? 30}d.
          </div>
        </div>

        {/* 3. PWE vs GROUND ADVANTAGE */}
        <div className="bg-slate-950/85 border border-slate-800 rounded-xl p-3 space-y-2">
          <div className="font-bold text-sky-300">✉️ PWE vs 📦 Ground Advantage</div>
          <div className="grid grid-cols-2 gap-2">
            <label className="block">
              <span className="text-[10px] text-slate-400">PWE Max ($)</span>
              <input type="number" step="1" value={shp.pwe_max_value ?? 50} onChange={(e) => patchNested('shipping', 'pwe_max_value', parseFloat(e.target.value) || 50)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono" />
            </label>
            <label className="block">
              <span className="text-[10px] text-slate-400">PWE Max (oz)</span>
              <input type="number" step="0.5" value={shp.pwe_max_weight_oz ?? 3.0} onChange={(e) => patchNested('shipping', 'pwe_max_weight_oz', parseFloat(e.target.value) || 3.0)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono" />
            </label>
            <label className="block">
              <span className="text-[10px] text-slate-400">PWE Min–Max ($)</span>
              <div className="flex gap-1">
                <input type="number" step="0.05" value={shp.pwe_min_rate ?? 0.78} onChange={(e) => patchNested('shipping', 'pwe_min_rate', parseFloat(e.target.value) || 0.78)} className="w-1/2 bg-slate-900 border border-slate-700 rounded-lg px-1.5 py-1 font-mono" />
                <input type="number" step="0.05" value={shp.pwe_max_rate ?? 3.83} onChange={(e) => patchNested('shipping', 'pwe_max_rate', parseFloat(e.target.value) || 3.83)} className="w-1/2 bg-slate-900 border border-slate-700 rounded-lg px-1.5 py-1 font-mono" />
              </div>
            </label>
            <label className="block">
              <span className="text-[10px] text-slate-400">Ground Min–Max ($)</span>
              <div className="flex gap-1">
                <input type="number" step="0.10" value={shp.ground_advantage_min_rate ?? 5.90} onChange={(e) => patchNested('shipping', 'ground_advantage_min_rate', parseFloat(e.target.value) || 5.90)} className="w-1/2 bg-slate-900 border border-slate-700 rounded-lg px-1.5 py-1 font-mono" />
                <input type="number" step="0.25" value={shp.ground_advantage_max_rate ?? 12.00} onChange={(e) => patchNested('shipping', 'ground_advantage_max_rate', parseFloat(e.target.value) || 12.00)} className="w-1/2 bg-slate-900 border border-slate-700 rounded-lg px-1.5 py-1 font-mono" />
              </div>
            </label>
          </div>
        </div>

        {/* 4. MIN ORDER & BUNDLE DISCOUNTS */}
        <div className="bg-slate-950/85 border border-slate-800 rounded-xl p-3 space-y-2">
          <div className="font-bold text-amber-300">📦 Min-Order &amp; Bundle Tiers</div>
          <div className="grid grid-cols-2 gap-2">
            <label className="block">
              <span className="text-[10px] text-slate-400">Min Order ($)</span>
              <input type="number" step="0.25" value={bf.min_order_total ?? 2.00} onChange={(e) => patchNested('bundles_and_fees', 'min_order_total', parseFloat(e.target.value) || 2.0)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono" />
            </label>
            <label className="block">
              <span className="text-[10px] text-slate-400">Sub-$1 Min Qty</span>
              <input type="number" min="1" value={bf.min_cards_under_dollar ?? 2} onChange={(e) => patchNested('bundles_and_fees', 'min_cards_under_dollar', parseInt(e.target.value, 10) || 2)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono" />
            </label>
          </div>
          <div className="space-y-1 pt-0.5">
            {tiers.map((t, idx) => (
              <div key={idx} className="flex items-center gap-1.5 text-[11px]">
                <input type="number" min="2" value={t.min_cards} onChange={(e) => patchBundleTier(idx, 'min_cards', parseInt(e.target.value, 10) || 2)} className="w-12 bg-slate-900 border border-slate-700 rounded px-1.5 py-0.5 font-mono" />
                <span className="text-slate-400">+ cards &rarr;</span>
                <input type="number" step="1" value={t.discount_pct} onChange={(e) => patchBundleTier(idx, 'discount_pct', parseFloat(e.target.value) || 0)} className="w-14 bg-slate-900 border border-slate-700 rounded px-1.5 py-0.5 font-mono text-emerald-300" />
                <span className="text-slate-400">% off</span>
              </div>
            ))}
          </div>
        </div>
      </div>

      {/* LIVE NET POCKET PROFIT PREVIEW CALCULATOR */}
      <div className="rounded-xl bg-slate-950/90 border border-emerald-700/45 p-3.5 space-y-2.5 text-xs">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div className="font-extrabold text-emerald-300">🧮 Live Net Pocket Profit Preview</div>
          <div className="flex flex-wrap items-center gap-2">
            <label className="inline-flex items-center gap-1">
              <span className="text-slate-400">Unit Ask ($):</span>
              <input
                type="number"
                step="0.25"
                value={calcParams.unit_price}
                onChange={(e) => {
                  const next = { ...calcParams, unit_price: e.target.value };
                  setCalcParams(next);
                  runLivePreview(policy, next);
                }}
                className="w-20 bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono text-white"
              />
            </label>
            <label className="inline-flex items-center gap-1">
              <span className="text-slate-400">Cards:</span>
              <input
                type="number"
                min="1"
                value={calcParams.card_count}
                onChange={(e) => {
                  const next = { ...calcParams, card_count: e.target.value };
                  setCalcParams(next);
                  runLivePreview(policy, next);
                }}
                className="w-16 bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono text-white"
              />
            </label>
            <select
              value={calcParams.platform}
              onChange={(e) => {
                const next = { ...calcParams, platform: e.target.value };
                setCalcParams(next);
                runLivePreview(policy, next);
              }}
              className="bg-slate-900 border border-slate-700 rounded-lg px-2.5 py-1 font-semibold text-white"
            >
              <option value="collx">CollX</option>
              <option value="ebay">eBay</option>
            </select>
            <label className="inline-flex items-center gap-1.5 cursor-pointer text-slate-300">
              <input
                type="checkbox"
                checked={calcParams.buyer_pays_shipping}
                onChange={(e) => {
                  const next = { ...calcParams, buyer_pays_shipping: e.target.checked };
                  setCalcParams(next);
                  runLivePreview(policy, next);
                }}
                className="accent-emerald-500"
              />
              <span>Buyer pays shipping</span>
            </label>
          </div>
        </div>

        <div className="grid grid-cols-2 md:grid-cols-6 gap-2 font-mono">
          <div className="bg-slate-900/90 border border-slate-800 rounded-lg p-2">
            <div className="text-[10px] text-slate-400 font-sans">Gross / Bundle Sale</div>
            <div className="text-white font-bold">
              ${safeNum(activePrev.discounted_sale_price, 0).toFixed(2)}
              {safeNum(activePrev.discount_pct, 0) > 0 && <span className="text-[10px] text-amber-300 ml-1">(-{activePrev.discount_pct}%)</span>}
            </div>
          </div>
          <div className="bg-slate-900/90 border border-slate-800 rounded-lg p-2">
            <div className="text-[10px] text-slate-400 font-sans">Shipping Tier</div>
            <div className="text-sky-300 font-bold text-[11px] truncate">{activePrev.shipping_tier || 'PWE'}</div>
          </div>
          <div className="bg-slate-900/90 border border-slate-800 rounded-lg p-2">
            <div className="text-[10px] text-slate-400 font-sans">Est. Postage</div>
            <div className="text-slate-200 font-bold">${safeNum(activePrev.shipping_cost_est, 0).toFixed(2)}</div>
          </div>
          <div className="bg-slate-900/90 border border-slate-800 rounded-lg p-2">
            <div className="text-[10px] text-slate-400 font-sans">Platform Fee</div>
            <div className="text-rose-300 font-bold">-${safeNum(activePrev.platform_fee, 0).toFixed(2)}</div>
          </div>
          <div className="bg-slate-900/90 border border-slate-800 rounded-lg p-2">
            <div className="text-[10px] text-slate-400 font-sans">Supplies COGS</div>
            <div className="text-rose-300 font-bold">-${safeNum(activePrev.supplies_cost, 0).toFixed(2)}</div>
          </div>
          <div className="bg-emerald-950/75 border border-emerald-600/75 rounded-lg p-2">
            <div className="text-[10px] text-emerald-300 font-sans font-bold">Net Pocket Profit</div>
            <div className={`text-sm font-extrabold ${safeNum(activePrev.net_pocket_profit, 0) >= 0 ? 'text-emerald-300' : 'text-rose-300'}`}>
              ${safeNum(activePrev.net_pocket_profit, 0).toFixed(2)}
            </div>
          </div>
        </div>
        {activePrev.requires_bundle_min_order && (
          <div className="text-[11px] text-amber-300 font-semibold">
            ⚠️ Below min-order policy (${safeNum(activePrev.min_order_total, 2).toFixed(2)} or {activePrev.min_cards_under_dollar ?? 2}+ sub-$1 cards) — recommend bundling!
          </div>
        )}
      </div>

      {/* VALUATION ENGINE V2 CONTROLS + DYNAMIC PORTFOLIO FLOOR + QUOTA TELEMETRY */}
      <div className="grid grid-cols-1 lg:grid-cols-12 gap-3 text-xs">
        <div className="lg:col-span-7 bg-slate-950/90 border border-fuchsia-700/45 rounded-xl p-3 space-y-2.5">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <div className="font-extrabold text-fuchsia-300">🧠 Valuation Engine v2 Controls &amp; Fee Rules</div>
            <span className="px-2 py-0.5 rounded-full bg-slate-900 border border-slate-700 font-mono text-[10px] text-sky-300">
              eBay Tiered Fee: 13.25% + ${safeNum(bf.ebay_fixed_fee_under_10, 0.30).toFixed(2)} (&le;$10) / ${safeNum(bf.ebay_fixed_fee_over_10, 0.40).toFixed(2)} (&gt;$10)
            </span>
          </div>
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-2">
            <label className="block">
              <span className="text-[10px] text-slate-400">AI Escalation Floor ($)</span>
              <input type="number" step="0.50" min="0" value={v2.ai_escalation_min_usd ?? 5.00} onChange={(e) => patchNested('valuation_v2', 'ai_escalation_min_usd', parseFloat(e.target.value) || 0)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono" />
            </label>
            <label className="block">
              <span className="text-[10px] text-slate-400">AI Daily Cap ($)</span>
              <input type="number" step="0.50" min="0" value={v2.ai_daily_budget_usd ?? 5.00} onChange={(e) => patchNested('valuation_v2', 'ai_daily_budget_usd', parseFloat(e.target.value) || 0)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono" />
            </label>
            <label className="block">
              <span className="text-[10px] text-slate-400">AI Monthly Cap ($)</span>
              <input type="number" step="1.00" min="0" value={v2.ai_monthly_budget_usd ?? 50.00} onChange={(e) => patchNested('valuation_v2', 'ai_monthly_budget_usd', parseFloat(e.target.value) || 0)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono" />
            </label>
            <label className="block">
              <span className="text-[10px] text-slate-400">Stale Comp Days</span>
              <input type="number" min="1" value={v2.stale_comp_days ?? 90} onChange={(e) => patchNested('valuation_v2', 'stale_comp_days', parseInt(e.target.value, 10) || 90)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono" />
            </label>
            <label className="block">
              <span className="text-[10px] text-slate-400">Default AI Model</span>
              <select value={v2.default_ai_model || 'gemini-4-hydrogen'} onChange={(e) => patchNested('valuation_v2', 'default_ai_model', e.target.value)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono">
                <option value="gemini-4-hydrogen">gemini-4-hydrogen</option>
                <option value="gemini-4-neon">gemini-4-neon</option>
              </select>
            </label>
            <label className="block">
              <span className="text-[10px] text-slate-400">Thinking Level</span>
              <select value={v2.default_thinking_level || 'medium'} onChange={(e) => patchNested('valuation_v2', 'default_thinking_level', e.target.value)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono">
                <option value="low">low</option>
                <option value="medium">medium</option>
                <option value="high">high</option>
                <option value="xhigh">xhigh</option>
              </select>
            </label>
            <label className="block">
              <span className="text-[10px] text-slate-400">SlabSquatch Reminder (h)</span>
              <input type="number" min="1" step="1" value={sq.pending_reminder_hours ?? 48} onChange={(e) => patchNested('slabsquatch_automation', 'pending_reminder_hours', parseFloat(e.target.value) || 48)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono" />
            </label>
            <label className="block">
              <span className="text-[10px] text-slate-400">SlabSquatch Drive Folder</span>
              <input type="text" value={sq.watched_gdrive_dir || ''} onChange={(e) => patchNested('slabsquatch_automation', 'watched_gdrive_dir', e.target.value)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono text-[10.5px]" />
            </label>
          </div>
        </div>

        <div className="lg:col-span-5 bg-slate-950/90 border border-cyan-700/45 rounded-xl p-3 space-y-2">
          <div className="flex items-center justify-between gap-2">
            <label className="inline-flex items-center gap-2 cursor-pointer font-extrabold text-cyan-300">
              <input
                type="checkbox"
                checked={dp.enabled !== false}
                onChange={(e) => patchNested('dynamic_portfolio_floor', 'enabled', e.target.checked)}
                className="accent-cyan-500"
              />
              <span>⚖️ Dynamic Portfolio Floor</span>
            </label>
            <span className={`px-2 py-0.5 rounded-full text-[10px] font-bold border ${pfSum.portfolio_breakeven_met ? 'bg-emerald-950 border-emerald-600 text-emerald-200' : 'bg-slate-900 border-slate-700 text-slate-300'}`}>
              {pfSum.portfolio_breakeven_met ? '✓ Portfolio Breakeven Met' : 'Aggregate Preview'}
            </span>
          </div>
          <div className="grid grid-cols-2 sm:grid-cols-4 gap-1.5 font-mono text-[11px]">
            <div className="bg-slate-900/90 border border-slate-800 rounded-lg p-1.5">
              <div className="text-[9.5px] text-slate-400 font-sans">For-Sale COGS</div>
              <div className="font-bold text-white">${safeNum(pfSum.total_amortized_cogs_usd, 0).toFixed(2)}</div>
            </div>
            <div className="bg-slate-900/90 border border-slate-800 rounded-lg p-1.5">
              <div className="text-[9.5px] text-slate-400 font-sans">Hit Surplus Pool</div>
              <div className="font-bold text-emerald-300">${safeNum(pfSum.hit_surplus_pool_usd, 0).toFixed(2)}</div>
            </div>
            <div className="bg-slate-900/90 border border-slate-800 rounded-lg p-1.5">
              <div className="text-[9.5px] text-slate-400 font-sans">Sub-$1 Subsidized</div>
              <div className="font-bold text-amber-300">{pfSum.sub_dollar_base_count ?? 0} (${safeNum(pfSum.total_subsidy_applied_usd, 0).toFixed(2)})</div>
            </div>
            <div className="bg-slate-900/90 border border-slate-800 rounded-lg p-1.5">
              <div className="text-[9.5px] text-slate-400 font-sans">Avg Net / Card</div>
              <div className={`font-bold ${safeNum(pfSum.projected_avg_profit_per_card_usd, 0) >= 0 ? 'text-cyan-300' : 'text-rose-300'}`}>
                ${safeNum(pfSum.projected_avg_profit_per_card_usd, 0).toFixed(2)}
              </div>
            </div>
          </div>
        </div>
      </div>

      {/* LIVE API QUOTAS & AI CREDIT TELEMETRY BAR */}
      <div className="rounded-xl bg-slate-950/90 border border-slate-800 p-3 flex flex-wrap items-center justify-between gap-2 text-[11px] font-mono">
        <div className="font-sans font-bold text-slate-300">📡 API Quotas &amp; AI Telemetry:</div>
        <div className="flex flex-wrap items-center gap-2">
          <span className="px-2 py-0.5 rounded bg-slate-900 border border-slate-700 text-sky-300">
            eBay Browse: {v2Quotas?.ebay_browse?.used ?? 0}/{v2Quotas?.ebay_browse?.daily_budget ?? 5000}/d
          </span>
          <span className="px-2 py-0.5 rounded bg-slate-900 border border-slate-700 text-emerald-300">
            CardSightAI: {v2Quotas?.cardsight?.used ?? 0}/{v2Quotas?.cardsight?.limit ?? 750}/mo
          </span>
          <span className="px-2 py-0.5 rounded bg-slate-900 border border-slate-700 text-amber-300">
            CompSniper: {v2Quotas?.compsniper?.used ?? 0}/{v2Quotas?.compsniper?.limit ?? 100}/mo
          </span>
          <span className="px-2 py-0.5 rounded bg-slate-900 border border-slate-700 text-indigo-300">
            CompsAPI: {v2Quotas?.compsapi?.used ?? 0}/{v2Quotas?.compsapi?.limit ?? 100}/mo
          </span>
          <span className="px-2 py-0.5 rounded bg-fuchsia-950/80 border border-fuchsia-700/70 text-fuchsia-200">
            Gemini 4: ${safeNum(aiBud.daily_spent_usd, 0).toFixed(3)}/${safeNum(aiBud.daily_cap_usd, 5).toFixed(2)} d • ${safeNum(aiBud.monthly_spent_usd, 0).toFixed(2)}/${safeNum(aiBud.monthly_cap_usd, 50).toFixed(2)} mo ({safeNum(aiBud.cached_hit_rate_pct, 0).toFixed(0)}% cache)
          </span>
        </div>
      </div>

      {/* COMC RSS LEVEL-1 CHECKLIST PRICING FEEDS */}
      <div className="rounded-xl bg-slate-950/90 border border-emerald-700/45 p-3 space-y-2.5 text-xs">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <div>
            <div className="font-extrabold text-emerald-300">🏷️ COMC Feeds (Level-1 Active Floors, Auto-Discovery &amp; Fee Normalization)</div>
            <div className="text-[10.5px] text-slate-400">
              Polite public <span className="font-mono">/SearchFeed</span> (&ge;60m TTL, &ge;2.5s delay) cached in SQLite • {comcSummary?.total_cards_cached ?? 0} card floor(s) across {(comcSummary?.sets || []).length} set(s)
            </div>
          </div>
          <div className="flex flex-wrap items-center gap-2">
            <button
              type="button"
              disabled={comcDiscoverBusy}
              onClick={handleDiscoverComcFeeds}
              className="px-3 py-1.5 rounded-xl bg-indigo-700 hover:bg-indigo-600 disabled:opacity-40 text-white font-bold text-xs"
            >
              {comcDiscoverBusy ? '⏳ Discovering...' : '🔎 Auto-Discover Tracked Sets'}
            </button>
            <button
              type="button"
              disabled={comcSyncBusy || comcFeeds.length === 0}
              onClick={handleSyncComcFeeds}
              className="px-3 py-1.5 rounded-xl bg-emerald-700 hover:bg-emerald-600 disabled:opacity-40 text-white font-bold text-xs"
            >
              {comcSyncBusy ? '⏳ Syncing...' : '🔄 Sync Feeds Now'}
            </button>
          </div>
        </div>

        <div className="grid grid-cols-2 sm:grid-cols-6 gap-2">
          <label className="block">
            <span className="text-[10px] text-slate-400">Std Raw S&amp;H Back-Out ($)</span>
            <input type="number" step="0.05" min="0" value={comcShipFees.standard_raw ?? 0.50} onChange={(e) => patchComcShipFee('standard_raw', parseFloat(e.target.value) || 0)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono" />
          </label>
          <label className="block">
            <span className="text-[10px] text-slate-400">Relic / Jumbo Back-Out ($)</span>
            <input type="number" step="0.05" min="0" value={comcShipFees.thick_relic_jumbo ?? 1.00} onChange={(e) => patchComcShipFee('thick_relic_jumbo', parseFloat(e.target.value) || 0)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono" />
          </label>
          <label className="block">
            <span className="text-[10px] text-slate-400">Graded Slab Back-Out ($)</span>
            <input type="number" step="0.05" min="0" value={comcShipFees.graded_slab ?? 2.00} onChange={(e) => patchComcShipFee('graded_slab', parseFloat(e.target.value) || 0)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono" />
          </label>
          <label className="block">
            <span className="text-[10px] text-slate-400">Verify eBay Min ($)</span>
            <input type="number" step="0.25" min="0" value={comcPol.verify_ebay_min_usd ?? 4.00} onChange={(e) => patchNested('comc_rss', 'verify_ebay_min_usd', parseFloat(e.target.value) || 0)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono" />
          </label>
          <label className="block">
            <span className="text-[10px] text-slate-400">HTML Guest Markup (%)</span>
            <input type="number" step="0.5" min="0" max="50" value={Math.round(safeNum(comcPol.guest_html_markup_pct, 0.15) * 1000) / 10} onChange={(e) => patchNested('comc_rss', 'guest_html_markup_pct', Math.max(0, Math.min(0.50, (parseFloat(e.target.value) || 0) / 100)))} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono" />
          </label>
          <label className="block">
            <span className="text-[10px] text-slate-400">HTML Guest Fixed ($)</span>
            <input type="number" step="0.05" min="0" value={comcPol.guest_html_fixed_fee_usd ?? 0.25} onChange={(e) => patchNested('comc_rss', 'guest_html_fixed_fee_usd', parseFloat(e.target.value) || 0)} className="w-full bg-slate-900 border border-slate-700 rounded-lg px-2 py-1 font-mono" />
          </label>
        </div>

        <div className="grid grid-cols-1 md:grid-cols-12 gap-2 items-center">
          <input
            type="text"
            value={comcUrlInput}
            onChange={(e) => setComcUrlInput(e.target.value)}
            placeholder="Paste COMC /SearchFeed, Search.aspx, or /Cards/... URL"
            className="md:col-span-5 bg-slate-900 border border-slate-700 rounded-lg px-2.5 py-1.5 text-xs font-mono text-white"
          />
          <input
            type="text"
            value={comcSetInput}
            onChange={(e) => setComcSetInput(e.target.value)}
            placeholder="Optional Set Name (auto-detected if blank)"
            className="md:col-span-3 bg-slate-900 border border-slate-700 rounded-lg px-2.5 py-1.5 text-xs text-white"
          />
          <button
            type="button"
            disabled={comcBusy || !comcUrlInput.trim()}
            onClick={handleAddComcFeed}
            className="md:col-span-2 px-2.5 py-1.5 rounded-lg bg-sky-700 hover:bg-sky-600 disabled:opacity-40 text-white font-bold text-xs"
          >
            {comcBusy ? '⏳...' : '+ Add Feed'}
          </button>
          <div
            onDragOver={(e) => { e.preventDefault(); setComcDragOver(true); }}
            onDragLeave={() => setComcDragOver(false)}
            onDrop={(e) => {
              e.preventDefault();
              setComcDragOver(false);
              const f = e.dataTransfer?.files?.[0];
              if (f) handleComcFileUpload(f);
            }}
            onClick={() => !comcBusy && comcFileRef.current && comcFileRef.current.click()}
            className={`md:col-span-2 cursor-pointer rounded-lg border border-dashed px-2 py-1.5 text-center text-[11px] ${
              comcDragOver ? 'border-emerald-400 bg-emerald-950/60 text-emerald-100' : 'border-slate-700 hover:border-emerald-500/70 bg-slate-900 text-slate-300'
            }`}
          >
            <input
              ref={comcFileRef}
              type="file"
              accept=".rss,.xml,application/rss+xml,application/xml,text/xml"
              className="hidden"
              onChange={(e) => {
                const f = e.target.files?.[0];
                if (f) handleComcFileUpload(f);
                e.target.value = '';
              }}
            />
            Upload .rss/.xml
          </div>
        </div>

        {(comcFeeds.length > 0 || (comcSummary?.sets || []).length > 0) && (
          <div className="grid grid-cols-1 md:grid-cols-2 gap-2 pt-1">
            {comcFeeds.length > 0 && (
              <div className="rounded-lg border border-slate-800 bg-slate-900/80 p-2 space-y-1 max-h-28 overflow-auto">
                <div className="text-[10px] font-bold text-slate-400">Tracked Feeds ({comcFeeds.length})</div>
                {comcFeeds.map((fd) => {
                  const dst = String(fd.discovery_status || 'active');
                  const badgeCfg = dst === 'awaiting_checklist'
                    ? { label: 'Awaiting Checklist', cls: 'bg-sky-950 border-sky-700 text-sky-200' }
                    : dst === 'awaiting_comc_listing'
                    ? { label: 'Awaiting COMC', cls: 'bg-amber-950 border-amber-700 text-amber-200' }
                    : dst === 'manual_review'
                    ? { label: 'Manual Review', cls: 'bg-rose-950 border-rose-700 text-rose-200' }
                    : { label: 'Active', cls: 'bg-emerald-950 border-emerald-700 text-emerald-200' };
                  return (
                    <div key={fd.feed_id} className="flex items-center justify-between gap-2 text-[10.5px]">
                      <div className="flex items-center gap-1.5 min-w-0">
                        <span className={`px-1.5 py-0.5 rounded border text-[9px] font-bold shrink-0 ${badgeCfg.cls}`}>
                          {badgeCfg.label}
                        </span>
                        <span className="truncate text-slate-200 font-semibold" title={fd.feed_url || fd.set_name}>
                          {fd.set_name}{fd.subset_hint ? ` [${fd.subset_hint}]` : ''} • {fd.last_item_count || 0} items
                        </span>
                      </div>
                      <button type="button" onClick={() => handleDeleteComcFeed(fd.feed_id)} className="text-rose-400 hover:text-rose-300 font-bold shrink-0">✕</button>
                    </div>
                  );
                })}
              </div>
            )}
            {(comcSummary?.sets || []).length > 0 && (
              <div className="rounded-lg border border-slate-800 bg-slate-900/80 p-2 space-y-1 max-h-28 overflow-auto">
                <div className="text-[10px] font-bold text-slate-400">Cached Set Floors ({(comcSummary?.sets || []).length})</div>
                {(comcSummary.sets || []).map((st) => (
                  <div key={st.set_norm} className="flex items-center justify-between gap-2 text-[10.5px] font-mono">
                    <span className="truncate text-emerald-200">{st.set_name}</span>
                    <span className="text-slate-300 shrink-0">{st.card_count} cards{st.base_median_net_usd != null ? ` • med $${safeNum(st.base_median_net_usd, 0).toFixed(2)}` : ''}</span>
                  </div>
                ))}
              </div>
            )}
          </div>
        )}
      </div>

      {billingCircuitOpen && (
        <div className="rounded-xl bg-amber-950/75 border border-rose-500/75 p-3 flex flex-wrap items-center justify-between gap-2 text-xs">
          <div className="space-y-0.5 min-w-0 flex-1">
            <div className="font-extrabold text-amber-200">
              ⚠️ Gemini API HTTP 402 Billing Circuit-Breaker Open
            </div>
            <div className="text-[11px] text-rose-100/90">
              Google AI Studio Prepay billing requires a &gt;$0 balance ($5 min deposit to unlock Ultra monthly credits). Top up your Prepay balance, then click Reset Circuit Breaker without restarting the server.
              {billingCircuitReason ? <span className="ml-1 font-mono text-amber-300">({billingCircuitReason})</span> : null}
            </div>
          </div>
          <button
            type="button"
            disabled={resettingCircuit}
            onClick={handleResetBillingCircuit}
            className="px-3 py-1.5 rounded-xl bg-rose-700 hover:bg-rose-600 text-white font-bold text-xs shrink-0 disabled:opacity-50"
          >
            {resettingCircuit ? '⏳ Resetting...' : '🔄 Reset Circuit Breaker'}
          </button>
        </div>
      )}
    </div>
  );
}

export const StorefrontPricingPolicyStudioCard = PricingSettingsPanel;
