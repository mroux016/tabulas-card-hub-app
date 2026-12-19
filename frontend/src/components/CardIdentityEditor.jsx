const getReact = () => (typeof window !== 'undefined' && window.React ? window.React : React);

function normalizeOptionFields(opt) {
  if (!opt || typeof opt !== 'object') return null;
  const name = String(opt.name || opt.subset_name || opt.subset || '').trim();
  const printRun = String(opt.print_run ?? opt.printRun ?? '').trim();
  const attributes =
    typeof opt.attributes === 'string'
      ? opt.attributes.trim()
      : String(opt.attributes_text || opt.attributes_str || '').trim();
  return {
    name,
    card_number: String(opt.card_number ?? opt.cardNumber ?? '').trim(),
    matches_card_number: Boolean(opt.matches_card_number),
    print_run: printRun,
    attributes,
    is_auto: Boolean(opt.is_auto ?? opt.Is_Auto),
    auto_type: String(opt.auto_type ?? opt.Auto_Type ?? '').trim(),
    is_relic: Boolean(opt.is_relic ?? opt.Is_Relic),
    relic_type: String(opt.relic_type ?? opt.Relic_Type ?? '').trim(),
    is_rookie: Boolean(opt.is_rookie ?? opt.Is_Rookie),
    is_base: /^(base|base\s+insert|base\s+set)$/i.test(name),
  };
}

function truthyFlag(v) {
  if (typeof v === 'boolean') return v;
  const s = String(v ?? '').trim().toLowerCase();
  return s === 'true' || s === '1' || s === 'yes' || s === 'y';
}

function draftFromCard(card) {
  const c = card || {};
  return {
    Set: String(c.Set ?? c.set_name ?? c.set ?? '').trim(),
    'Card Number': String(c['Card Number'] ?? c.Card_Number ?? c.card_number ?? '').trim(),
    Player: String(c.Player ?? c.player ?? '').trim(),
    Team: String(c.Team ?? c.team ?? '').trim(),
    'Subset / Parallel': String(c['Subset / Parallel'] ?? c.Subset ?? c.subset ?? '').trim(),
    'Print Run': String(c['Print Run'] ?? c.Print_Run ?? c.print_run ?? '').trim(),
    Attributes: String(c.Attributes ?? c.attributes ?? '').trim(),
    Is_Auto: truthyFlag(c.Is_Auto ?? c.is_auto),
    Auto_Type: String(c.Auto_Type ?? c.auto_type ?? '').trim(),
    Is_Relic: truthyFlag(c.Is_Relic ?? c.is_relic),
    Relic_Type: String(c.Relic_Type ?? c.relic_type ?? '').trim(),
    Is_Rookie: truthyFlag(c.Is_Rookie ?? c.is_rookie),
    Hold_Tag: String(c.Hold_Tag ?? c.hold_tag ?? '').trim(),
    Status: String(c.Status ?? c.status ?? '').trim(),
  };
}

export function CardIdentityEditor({
  sku,
  card,
  compact = false,
  onSaved = null,
  onSaveAndRefreshComps = null,
  onCancel = null,
  pushNotification = null,
  testId = 'card-identity-editor',
  initialSubsetOptions = null,
  confirmAudit = true,
}) {
  const R = getReact();
  const { useState, useEffect, useRef, useCallback, useMemo } = R;

  const normalizeSubsetList = (rawList) => {
    const arr = Array.isArray(rawList) ? rawList : [];
    const normalized = arr
      .map(normalizeOptionFields)
      .filter((o) => o && o.name);
    const seen = new Set();
    const deduped = [];
    for (const opt of normalized) {
      const key = `${opt.name.toLowerCase()}::${opt.card_number.toLowerCase()}`;
      if (!seen.has(key)) {
        seen.add(key);
        deduped.push(opt);
      }
    }
    return deduped;
  };

  const resolvedSku = String(sku || card?.SKU || card?.sku || '').trim();

  const [draft, setDraft] = useState(() => draftFromCard(card));
  const [subsetOptions, setSubsetOptions] = useState(() =>
    Array.isArray(initialSubsetOptions) ? normalizeSubsetList(initialSubsetOptions) : []
  );
  const [lookupLoading, setLookupLoading] = useState(false);
  const [saving, setSaving] = useState(false);
  const [savingRefresh, setSavingRefresh] = useState(false);
  const [statusMsg, setStatusMsg] = useState(null);
  const [errorMsg, setErrorMsg] = useState(null);
  const [manualOverride, setManualOverride] = useState(false);
  const [manualEditedAfterParallel, setManualEditedAfterParallel] = useState(false);
  const [lastSyncedParallel, setLastSyncedParallel] = useState('');
  const [checklistPlayers, setChecklistPlayers] = useState([]);

  const abortRef = useRef(null);
  const lookupAbortRef = useRef(null);
  const lastSkuRef = useRef(resolvedSku);

  useEffect(() => {
    const next = draftFromCard(card);
    setDraft(next);
    if (lastSkuRef.current !== resolvedSku) {
      lastSkuRef.current = resolvedSku;
      setManualOverride(false);
      setManualEditedAfterParallel(false);
      setLastSyncedParallel('');
      setStatusMsg(null);
      setErrorMsg(null);
    }
  }, [resolvedSku, card?.SKU, card?.sku, card?.Set, card?.['Card Number'], card?.['Subset / Parallel'], card?.['Print Run'], card?.Player]);

  // Re-sync seeded subsetOptions when initialSubsetOptions arrives/changes for the current SKU
  useEffect(() => {
    if (Array.isArray(initialSubsetOptions) && initialSubsetOptions.length > 0) {
      setSubsetOptions(normalizeSubsetList(initialSubsetOptions));
    }
  }, [resolvedSku, initialSubsetOptions]);

  // Debounced parallel-options lookup with AbortController
  useEffect(() => {
    const setName = (draft.Set || '').trim();
    const cardNum = (draft['Card Number'] || '').trim();
    if (!setName) {
      setSubsetOptions([]);
      return undefined;
    }
    const timer = setTimeout(() => {
      if (abortRef.current) {
        try { abortRef.current.abort(); } catch (_) {}
      }
      const ctrl = new AbortController();
      abortRef.current = ctrl;
      setLookupLoading(true);
      const qs = new URLSearchParams({
        set_name: setName,
        card_number: cardNum,
        player: (draft.Player || '').trim(),
      });
      fetch(`/api/batches/parallel-options?${qs.toString()}`, { signal: ctrl.signal })
        .then((r) => (r.ok ? r.json() : null))
        .then((data) => {
          if (!data || ctrl.signal.aborted) return;
          const rawList = Array.isArray(data.subset_options)
            ? data.subset_options
            : Array.isArray(data.options)
              ? data.options
              : [];
          const normalized = normalizeSubsetList(rawList);
          setSubsetOptions(normalized);
        })
        .catch((err) => {
          if (err && err.name === 'AbortError') return;
        })
        .finally(() => {
          if (abortRef.current === ctrl) setLookupLoading(false);
        });
    }, 120);

    return () => {
      clearTimeout(timer);
    };
  }, [draft.Set, draft['Card Number']]);

  // Debounced checklist lookup for Player/Team autofill
  useEffect(() => {
    const setName = (draft.Set || '').trim();
    const cardNum = (draft['Card Number'] || '').trim();
    if (!setName || !cardNum) {
      setChecklistPlayers([]);
      return undefined;
    }
    const timer = setTimeout(() => {
      if (lookupAbortRef.current) {
        try { lookupAbortRef.current.abort(); } catch (_) {}
      }
      const ctrl = new AbortController();
      lookupAbortRef.current = ctrl;
      const qs = new URLSearchParams({
        set_name: setName,
        card_number: cardNum,
      });
      fetch(`/api/checklists/lookup?${qs.toString()}`, { signal: ctrl.signal })
        .then((r) => (r.ok ? r.json() : null))
        .then((data) => {
          if (!data || ctrl.signal.aborted) return;
          const matches = Array.isArray(data.matches) ? data.matches : [];
          setChecklistPlayers(matches.slice(0, 12));
        })
        .catch(() => {});
    }, 120);

    return () => clearTimeout(timer);
  }, [draft.Set, draft['Card Number']]);

  useEffect(() => {
    return () => {
      if (abortRef.current) try { abortRef.current.abort(); } catch (_) {}
      if (lookupAbortRef.current) try { lookupAbortRef.current.abort(); } catch (_) {}
    };
  }, []);

  const updateField = useCallback((field, value, isAttributeField = false) => {
    setDraft((prev) => ({ ...prev, [field]: value }));
    setErrorMsg(null);
    if (isAttributeField) {
      setManualEditedAfterParallel(true);
    }
  }, []);

  const applyOptionAttributes = useCallback(
    async (chosenName, explicitOpt = null) => {
      const targetName = String(chosenName || '').trim();
      setDraft((prev) => ({ ...prev, 'Subset / Parallel': targetName }));
      setErrorMsg(null);
      setLastSyncedParallel(targetName);
      setManualEditedAfterParallel(false);

      const matched =
        explicitOpt ||
        subsetOptions.find(
          (o) =>
            o.name.toLowerCase() === targetName.toLowerCase() &&
            (o.matches_card_number || !draft['Card Number'])
        ) ||
        subsetOptions.find((o) => o.name.toLowerCase() === targetName.toLowerCase()) ||
        null;

      if (matched) {
        setDraft((prev) => ({
          ...prev,
          'Subset / Parallel': matched.name || targetName,
          'Card Number': matched.card_number && !matched.matches_card_number ? matched.card_number : prev['Card Number'],
          'Print Run': matched.print_run,
          Attributes: matched.attributes,
          Is_Auto: matched.is_auto,
          Auto_Type: matched.auto_type,
          Is_Relic: matched.is_relic,
          Relic_Type: matched.relic_type,
          Is_Rookie: matched.is_rookie,
        }));
        setStatusMsg(`Synced checklist attributes for "${matched.name || targetName}"`);
        return;
      }

      // Fallback: ask backend to resolve attributes for custom / unloaded subset
      if (draft.Set && targetName) {
        try {
          const resp = await fetch('/api/checklist/resolve-attributes', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
              set_name: draft.Set,
              card_number: draft['Card Number'],
              subset: targetName,
              player: draft.Player,
            }),
          });
          if (resp.ok) {
            const data = await resp.json();
            const attrs = data.attributes || data.resolved || data;
            if (attrs && typeof attrs === 'object') {
              const pr = String(attrs.print_run ?? attrs.Print_Run ?? '').trim();
              const attrStr =
                typeof attrs.attributes === 'string'
                  ? attrs.attributes.trim()
                  : String(attrs.attributes_str || '').trim();
              setDraft((prev) => ({
                ...prev,
                'Print Run': pr || (data.found ? '' : prev['Print Run']),
                Attributes: attrStr || (data.found ? '' : prev.Attributes),
                Is_Auto: attrs.is_auto !== undefined ? Boolean(attrs.is_auto) : prev.Is_Auto,
                Auto_Type: attrs.auto_type !== undefined ? String(attrs.auto_type || '') : prev.Auto_Type,
                Is_Relic: attrs.is_relic !== undefined ? Boolean(attrs.is_relic) : prev.Is_Relic,
                Relic_Type: attrs.relic_type !== undefined ? String(attrs.relic_type || '') : prev.Relic_Type,
                Is_Rookie: attrs.is_rookie !== undefined ? Boolean(attrs.is_rookie) : prev.Is_Rookie,
              }));
              setStatusMsg(
                data.found === false
                  ? `No exact checklist match for "${targetName}" — keeping custom values`
                  : `Resolved attributes for "${targetName}"`
              );
            }
          }
        } catch (_) {}
      }
    },
    [subsetOptions, draft.Set, draft['Card Number'], draft.Player]
  );

  const quickBaseLabel = useMemo(() => {
    const baseInsert = subsetOptions.find((o) => /^base\s+insert$/i.test(o.name));
    if (baseInsert) return baseInsert.name;
    const base = subsetOptions.find((o) => /^base$/i.test(o.name));
    if (base) return base.name;
    return 'Base';
  }, [subsetOptions]);

  const performSave = useCallback(
    async (alsoRefreshComps = false) => {
      if (!resolvedSku) {
        setErrorMsg('No SKU selected for saving.');
        return;
      }
      setErrorMsg(null);
      setStatusMsg(null);
      if (alsoRefreshComps) setSavingRefresh(true);
      else setSaving(true);

      const updates = {
        Set: draft.Set,
        'Card Number': draft['Card Number'],
        Player: draft.Player,
        Team: draft.Team,
        'Subset / Parallel': draft['Subset / Parallel'],
        'Print Run': draft['Print Run'],
        Attributes: draft.Attributes,
        Is_Auto: draft.Is_Auto ? 'True' : 'False',
        Auto_Type: draft.Auto_Type,
        Is_Relic: draft.Is_Relic ? 'True' : 'False',
        Relic_Type: draft.Relic_Type,
        Is_Rookie: draft.Is_Rookie ? 'True' : 'False',
        Hold_Tag: draft.Hold_Tag,
        Status: draft.Status,
      };

      try {
        const resp = await fetch(`/api/inventory/${encodeURIComponent(resolvedSku)}`, {
          method: 'PATCH',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            updates,
            confirm_deviation: Boolean(manualOverride || manualEditedAfterParallel),
            manual_subset_override: Boolean(manualOverride),
            confirm_audit: Boolean(confirmAudit),
          }),
        });
        const data = await resp.json().catch(() => ({}));
        if (!resp.ok || data.ok === false || data.success === false) {
          const msg = data.error || data.message || `Save failed (HTTP ${resp.status})`;
          setErrorMsg(msg);
          if (typeof pushNotification === 'function') pushNotification('error', msg);
          return;
        }
        const updatedRow = data.row || Object.assign({}, card || {}, updates, { SKU: resolvedSku });
        const msText = data.elapsed_ms ? ` (${Math.round(data.elapsed_ms)} ms)` : '';
        const warnText =
          Array.isArray(data.warnings) && data.warnings.length > 0
            ? ` • ${data.warnings.length} warning(s)`
            : '';
        setStatusMsg(`Saved ${resolvedSku}${msText}${warnText}`);
        if (typeof pushNotification === 'function') {
          pushNotification('success', `Saved ${resolvedSku}${msText}`);
        }
        if (typeof onSaved === 'function') {
          onSaved(updatedRow, data);
        }
        if (alsoRefreshComps && typeof onSaveAndRefreshComps === 'function') {
          await onSaveAndRefreshComps(updatedRow, data);
        }
      } catch (err) {
        const msg = err?.message || 'Network error saving card.';
        setErrorMsg(msg);
        if (typeof pushNotification === 'function') pushNotification('error', msg);
      } finally {
        setSaving(false);
        setSavingRefresh(false);
      }
    },
    [resolvedSku, draft, manualOverride, manualEditedAfterParallel, confirmAudit, card, onSaved, onSaveAndRefreshComps, pushNotification]
  );

  const gridCols = compact ? 'grid-cols-2' : 'grid-cols-2 md:grid-cols-4';
  const inputCls =
    'w-full bg-slate-950 border border-slate-700 focus:border-sky-500 focus:outline-none rounded-lg px-2 py-1 text-xs text-slate-100';
  const labelCls = 'block text-[10px] font-bold uppercase tracking-wide text-slate-400 mb-0.5';

  return (
    <div
      data-testid={testId}
      className={`${compact ? 'p-2.5' : 'p-3.5'} rounded-xl bg-slate-900/90 border border-slate-700/80 space-y-2.5`}
    >
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div className="flex items-center gap-2 min-w-0">
          <span className="text-xs font-extrabold text-sky-300">
            ✏️ Card Identity &amp; Parallel
          </span>
          {resolvedSku && (
            <span className="px-1.5 py-0.5 rounded bg-slate-950 border border-slate-700 font-mono text-[10px] text-slate-300">
              {resolvedSku}
            </span>
          )}
          {lookupLoading && (
            <span className="text-[10px] text-amber-300 font-semibold">⏳ Loading parallels…</span>
          )}
        </div>
        <button
          type="button"
          data-testid="cie-quick-base-btn"
          onClick={() => applyOptionAttributes(quickBaseLabel)}
          className="px-2 py-0.5 rounded-full bg-emerald-950/90 hover:bg-emerald-800 border border-emerald-600/70 text-[10px] font-bold text-emerald-200"
          title={`Quick-set subset to ${quickBaseLabel} and sync attributes`}
        >
          ⚡ {quickBaseLabel}
        </button>
      </div>

      <div className={`grid ${gridCols} gap-2`}>
        <div className={compact ? 'col-span-2' : 'col-span-2'}>
          <label className={labelCls}>Set</label>
          <input
            type="text"
            value={draft.Set}
            onChange={(e) => updateField('Set', e.target.value)}
            className={inputCls}
            placeholder="e.g. 2024 Topps Chrome"
          />
        </div>
        <div>
          <label className={labelCls}>Card Number</label>
          <input
            type="text"
            value={draft['Card Number']}
            onChange={(e) => updateField('Card Number', e.target.value)}
            className={`${inputCls} font-mono`}
            placeholder="e.g. 123"
          />
        </div>
        <div>
          <label className={labelCls}>Print Run</label>
          <input
            type="text"
            data-testid="cie-print-run-input"
            value={draft['Print Run']}
            onChange={(e) => updateField('Print Run', e.target.value, true)}
            className={`${inputCls} font-mono`}
            placeholder="e.g. 25"
          />
        </div>
        <div>
          <label className={labelCls}>Player</label>
          <input
            type="text"
            value={draft.Player}
            onChange={(e) => updateField('Player', e.target.value)}
            list={`cie-players-${resolvedSku || 'default'}`}
            className={inputCls}
            placeholder="Player name"
          />
          {checklistPlayers.length > 0 && (
            <datalist id={`cie-players-${resolvedSku || 'default'}`}>
              {checklistPlayers.map((m, idx) => (
                <option key={`${m.player || ''}-${idx}`} value={m.player || m.Player || ''} />
              ))}
            </datalist>
          )}
        </div>
        <div>
          <label className={labelCls}>Team</label>
          <input
            type="text"
            value={draft.Team}
            onChange={(e) => updateField('Team', e.target.value)}
            className={inputCls}
            placeholder="Team"
          />
        </div>
        <div className={compact ? 'col-span-2' : 'col-span-2'}>
          <label className={labelCls}>Subset / Parallel</label>
          <div className="flex gap-1.5">
            {subsetOptions.length > 0 && (
              <select
                data-testid="cie-subset-select"
                value={
                  subsetOptions.some((o) => o.name.toLowerCase() === (draft['Subset / Parallel'] || '').toLowerCase())
                    ? subsetOptions.find((o) => o.name.toLowerCase() === (draft['Subset / Parallel'] || '').toLowerCase()).name
                    : ''
                }
                onChange={(e) => {
                  const val = e.target.value;
                  if (val) applyOptionAttributes(val);
                }}
                className={`${inputCls} max-w-[48%]`}
              >
                <option value="">Pick parallel…</option>
                {subsetOptions.map((opt) => (
                  <option key={`${opt.name}::${opt.card_number}`} value={opt.name}>
                    {opt.matches_card_number ? '★ ' : ''}
                    {opt.name}
                    {opt.print_run ? ` /${opt.print_run}` : ''}
                    {opt.is_auto ? ' [AUTO]' : ''}
                    {opt.is_relic ? ' [MEM]' : ''}
                  </option>
                ))}
              </select>
            )}
            <input
              type="text"
              data-testid="cie-subset-input"
              value={draft['Subset / Parallel']}
              onChange={(e) => updateField('Subset / Parallel', e.target.value)}
              onBlur={(e) => {
                const val = e.target.value.trim();
                if (val && val !== lastSyncedParallel && subsetOptions.some((o) => o.name.toLowerCase() === val.toLowerCase())) {
                  applyOptionAttributes(val);
                }
              }}
              className={inputCls}
              placeholder="Base / Parallel / Insert"
            />
          </div>
        </div>
        <div className={compact ? 'col-span-2' : 'col-span-2'}>
          <label className={labelCls}>Attributes</label>
          <input
            type="text"
            data-testid="cie-attributes-input"
            value={draft.Attributes}
            onChange={(e) => updateField('Attributes', e.target.value, true)}
            className={inputCls}
            placeholder="e.g. RC, SN, #/25, AU"
          />
        </div>
        <div>
          <label className={labelCls}>Auto Type</label>
          <input
            type="text"
            value={draft.Auto_Type}
            onChange={(e) => updateField('Auto_Type', e.target.value, true)}
            className={inputCls}
            placeholder="On-Card / Sticker"
          />
        </div>
        <div>
          <label className={labelCls}>Relic Type</label>
          <input
            type="text"
            value={draft.Relic_Type}
            onChange={(e) => updateField('Relic_Type', e.target.value, true)}
            className={inputCls}
            placeholder="Jersey / Patch"
          />
        </div>
        <div>
          <label className={labelCls}>Hold Tag</label>
          <input
            type="text"
            value={draft.Hold_Tag}
            onChange={(e) => updateField('Hold_Tag', e.target.value)}
            className={inputCls}
            placeholder="Optional hold tag"
          />
        </div>
        <div>
          <label className={labelCls}>Status</label>
          <input
            type="text"
            value={draft.Status}
            onChange={(e) => updateField('Status', e.target.value)}
            className={inputCls}
            placeholder="In Stock / Listed / Sold"
          />
        </div>
      </div>

      <div className="flex flex-wrap items-center gap-3 text-[11px] text-slate-200 pt-0.5">
        <label className="inline-flex items-center gap-1 cursor-pointer">
          <input
            type="checkbox"
            data-testid="cie-is-auto-checkbox"
            checked={Boolean(draft.Is_Auto)}
            onChange={(e) => updateField('Is_Auto', e.target.checked, true)}
          />
          <span>Auto</span>
        </label>
        <label className="inline-flex items-center gap-1 cursor-pointer">
          <input
            type="checkbox"
            checked={Boolean(draft.Is_Relic)}
            onChange={(e) => updateField('Is_Relic', e.target.checked, true)}
          />
          <span>Relic</span>
        </label>
        <label className="inline-flex items-center gap-1 cursor-pointer">
          <input
            type="checkbox"
            checked={Boolean(draft.Is_Rookie)}
            onChange={(e) => updateField('Is_Rookie', e.target.checked, true)}
          />
          <span>Rookie</span>
        </label>
        <label className="inline-flex items-center gap-1 cursor-pointer text-amber-300 ml-auto">
          <input
            type="checkbox"
            checked={manualOverride || manualEditedAfterParallel}
            onChange={(e) => {
              setManualOverride(e.target.checked);
              if (!e.target.checked) setManualEditedAfterParallel(false);
            }}
          />
          <span>Manual Override</span>
        </label>
      </div>

      {(errorMsg || statusMsg) && (
        <div
          className={`px-2.5 py-1.5 rounded-lg text-[11px] font-semibold ${
            errorMsg
              ? 'bg-rose-950/70 border border-rose-700/70 text-rose-200'
              : 'bg-emerald-950/60 border border-emerald-700/60 text-emerald-200'
          }`}
        >
          {errorMsg || statusMsg}
        </div>
      )}

      <div className="flex flex-wrap items-center justify-end gap-2 pt-1">
        {typeof onCancel === 'function' && (
          <button
            type="button"
            onClick={onCancel}
            className="px-2.5 py-1 rounded-lg bg-slate-800 hover:bg-slate-700 border border-slate-700 text-xs font-semibold text-slate-300"
          >
            Cancel
          </button>
        )}
        <button
          type="button"
          data-testid="cie-save-btn"
          disabled={saving || savingRefresh || !resolvedSku}
          onClick={() => performSave(false)}
          className="px-3 py-1 rounded-lg bg-sky-600 hover:bg-sky-500 disabled:opacity-50 text-white text-xs font-bold"
        >
          {saving ? '⏳ Saving…' : '💾 Save'}
        </button>
        {typeof onSaveAndRefreshComps === 'function' && (
          <button
            type="button"
            data-testid="cie-save-refresh-btn"
            disabled={saving || savingRefresh || !resolvedSku}
            onClick={() => performSave(true)}
            className="px-3 py-1 rounded-lg bg-emerald-600 hover:bg-emerald-500 disabled:opacity-50 text-white text-xs font-bold"
          >
            {savingRefresh ? '⏳ Saving & Refreshing…' : '🔄 Save & Refresh Comps'}
          </button>
        )}
      </div>
    </div>
  );
}

export default CardIdentityEditor;
