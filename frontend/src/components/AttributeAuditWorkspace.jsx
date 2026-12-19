const getReact = () => (typeof window !== 'undefined' && window.React ? window.React : React);

function isUnmatchedParallelRow(m) {
  if (!m || typeof m !== 'object') return false;
  if (m.unmatched_parallel || m.is_unmatched_parallel) return true;
  const issueType = String(m.issue_type || m.status || m.kind || '').toLowerCase();
  if (issueType.includes('unmatched_parallel') || issueType.includes('unmatched parallel')) return true;
  const cats = Array.isArray(m.mismatch_categories) ? m.mismatch_categories : [];
  return cats.some((c) => String(c || '').toLowerCase().includes('unmatched'));
}

export function AttributeAuditWorkspace({
  skin = {},
  attrAuditData,
  attrAuditLatestTs,
  attrAuditScopeMode,
  setAttrAuditScopeMode,
  attrAuditScopeSet,
  setAttrAuditScopeSet,
  attrAuditLoading,
  attrAuditNotice,
  attrAuditSetFilter,
  setAttrAuditSetFilter,
  attrAuditTypeFilter,
  setAttrAuditTypeFilter,
  attrAuditSearch,
  setAttrAuditSearch,
  attrAuditSelectedSkus,
  setAttrAuditSelectedSkus,
  attrAuditApplying,
  uniqueInvSets = [],
  liveInlineTasks = [],
  runAttributeAuditDryRun,
  handleCancelBackgroundTask,
  keepAsManualOverride,
  applyAttrAuditFixes,
  formatLocalTimestampWithUtc,
  onBack,
  backLabel = '← Back to Inventory',
  onOpenDeepDive,
}) {
  const rawMismatches = Array.isArray(attrAuditData?.mismatches) ? attrAuditData.mismatches : [];
  const activeAuditTask = (Array.isArray(liveInlineTasks) ? liveInlineTasks : []).find(
    (t) => t && t.job_type === 'audit_attributes' && ['RUNNING', 'STARTING'].includes(String(t.status || '').toUpperCase())
  );
  const setOpts = Array.from(new Set(rawMismatches.map((m) => m.set).filter(Boolean))).sort();
  const typeOpts = ['All', 'Unmatched Parallel', 'Auto', 'Print Run / Serial', 'Relic', 'Rookie', 'Subset', 'Player/Team'];
  const unmatchedCount = rawMismatches.filter(isUnmatchedParallelRow).length;
  const qLow = String(attrAuditSearch || '').trim().toLowerCase();

  const filteredMismatches = rawMismatches.filter((m) => {
    if (attrAuditSetFilter !== 'All' && m.set !== attrAuditSetFilter) return false;
    if (attrAuditTypeFilter !== 'All') {
      if (attrAuditTypeFilter === 'Unmatched Parallel') {
        if (!isUnmatchedParallelRow(m)) return false;
      } else {
        const cats = Array.isArray(m.mismatch_categories) ? m.mismatch_categories : [];
        const dKeys = Object.keys(m.diffs || {});
        if (!cats.includes(attrAuditTypeFilter) && !dKeys.includes(attrAuditTypeFilter)) return false;
      }
    }
    if (qLow) {
      const blob = `${m.sku || ''} ${m.set || ''} ${m.subset || ''} ${m.card_number || ''} ${m.player || ''}`.toLowerCase();
      if (!blob.includes(qLow)) return false;
    }
    return true;
  });

  const selectableFiltered = filteredMismatches.filter((m) => !isUnmatchedParallelRow(m));
  const selectedFilteredCount = selectableFiltered.filter((m) => attrAuditSelectedSkus[m.sku]).length;
  const totalSelectedCount = rawMismatches.filter((m) => !isUnmatchedParallelRow(m) && attrAuditSelectedSkus[m.sku]).length;

  const currentFilterState = {
    attrAuditSetFilter,
    attrAuditTypeFilter,
    attrAuditSearch,
    attrAuditScopeMode,
    attrAuditScopeSet,
  };

  const formatTs = (ts) => {
    if (!ts) return '';
    if (typeof formatLocalTimestampWithUtc === 'function') {
      return formatLocalTimestampWithUtc(ts)?.local || String(ts);
    }
    return String(ts);
  };

  return (
    <div data-testid="attribute-audit-workspace" className="space-y-4 pb-16">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-3">
          <button
            type="button"
            onClick={() => (typeof onBack === 'function' ? onBack() : null)}
            className="px-3 py-1.5 rounded-xl bg-slate-800 hover:bg-slate-700 border border-slate-700 text-xs font-bold text-slate-200"
          >
            {backLabel || '← Back to Inventory'}
          </button>
          <div>
            <h2 className="text-lg font-extrabold text-teal-200">🔍 Checklist Attribute Audit Workspace</h2>
            <p className="text-xs text-slate-400">
              Compares non-overridden inventory SKUs against Set Checklists using Card Number as primary anchor.
              {attrAuditLatestTs ? ` • Last scan: ${formatTs(attrAuditLatestTs)}` : ''}
            </p>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <select
            value={attrAuditScopeMode}
            onChange={(e) => setAttrAuditScopeMode(e.target.value)}
            className="bg-slate-950 border border-slate-700 rounded-xl px-2.5 py-1.5 text-xs text-slate-200"
          >
            <option value="all">Scope: All Inventory</option>
            <option value="filtered">Scope: Current Inventory Filters</option>
            <option value="sets">Scope: Specific Set</option>
          </select>
          {attrAuditScopeMode === 'sets' && (
            <select
              value={attrAuditScopeSet}
              onChange={(e) => setAttrAuditScopeSet(e.target.value)}
              className="bg-slate-950 border border-slate-700 rounded-xl px-2.5 py-1.5 text-xs text-slate-200 max-w-[220px]"
            >
              <option value="">Select Set...</option>
              {uniqueInvSets.map((s) => <option key={s} value={s}>{s}</option>)}
            </select>
          )}
          <button
            type="button"
            disabled={attrAuditLoading || Boolean(activeAuditTask)}
            onClick={() => runAttributeAuditDryRun()}
            className="px-3.5 py-1.5 rounded-xl bg-teal-700 hover:bg-teal-600 disabled:opacity-50 text-white text-xs font-bold"
          >
            {activeAuditTask || attrAuditLoading ? '⏳ Scanning...' : '🔄 Run Audit'}
          </button>
        </div>
      </div>

      {activeAuditTask && (
        <div className="p-3 rounded-2xl bg-teal-950/40 border border-teal-500/50 space-y-2 text-xs">
          <div className="flex items-center justify-between gap-2">
            <span className="font-bold text-teal-200">
              ⏳ {activeAuditTask.title} ({activeAuditTask.current || 0}/{activeAuditTask.total || 0} sets • {activeAuditTask.percent || 0}%)
            </span>
            <button
              type="button"
              onClick={() => handleCancelBackgroundTask(activeAuditTask.run_id || activeAuditTask.task_id)}
              className="px-2.5 py-1 rounded-lg bg-rose-800 hover:bg-rose-700 text-white text-[11px] font-bold"
            >
              ⏹ Cancel
            </button>
          </div>
          <div className="w-full h-1.5 bg-slate-900 rounded-full overflow-hidden">
            <div className="h-full bg-teal-400 transition-all" style={{ width: `${activeAuditTask.percent || 0}%` }} />
          </div>
          <div className="font-mono text-[11px] text-slate-300 truncate">{activeAuditTask.detail || 'Scanning...'}</div>
        </div>
      )}

      {attrAuditNotice && !activeAuditTask && (
        <div className="p-2.5 rounded-xl bg-sky-950/50 border border-sky-700/60 text-xs text-sky-200">{attrAuditNotice}</div>
      )}

      <div className={`${skin.cardBg || 'bg-slate-900/80'} border ${skin.border || 'border-slate-800'} rounded-2xl p-3 space-y-2.5 text-xs`}>
        <div className="flex flex-wrap items-center gap-2">
          <span className="px-2.5 py-1 rounded-lg bg-slate-950 border border-slate-800 font-mono text-slate-300">
            Scanned: {attrAuditData?.scanned ?? 0}
          </span>
          <span className="px-2.5 py-1 rounded-lg bg-amber-950/70 border border-amber-700 font-mono text-amber-200">
            Mismatches: {rawMismatches.length}
          </span>
          {unmatchedCount > 0 && (
            <span className="px-2.5 py-1 rounded-lg bg-orange-950/80 border border-orange-600/80 font-mono text-orange-200">
              ⚠️ Unmatched Parallels: {unmatchedCount}
            </span>
          )}
          <span className="px-2.5 py-1 rounded-lg bg-slate-950 border border-slate-800 font-mono text-slate-400">
            Overridden Skipped: {attrAuditData?.skipped_overridden ?? 0}
          </span>
          <select
            value={attrAuditSetFilter}
            onChange={(e) => setAttrAuditSetFilter(e.target.value)}
            className="bg-slate-950 border border-slate-700 rounded-xl px-2.5 py-1 text-xs text-slate-200 max-w-[220px]"
          >
            <option value="All">All Sets ({setOpts.length})</option>
            {setOpts.map((s) => <option key={s} value={s}>{s}</option>)}
          </select>
          <input
            value={attrAuditSearch}
            onChange={(e) => setAttrAuditSearch(e.target.value)}
            placeholder="Search SKU, player, #..."
            className="bg-slate-950 border border-slate-700 rounded-xl px-3 py-1 text-xs text-slate-200 min-w-[180px]"
          />
          <div className="ml-auto flex items-center gap-1.5">
            <button
              type="button"
              onClick={() => {
                setAttrAuditSelectedSkus((prev) => {
                  const next = { ...prev };
                  selectableFiltered.forEach((m) => { if (m.sku) next[m.sku] = true; });
                  return next;
                });
              }}
              className="px-2.5 py-1 rounded-lg bg-slate-800 hover:bg-slate-700 text-[11px] font-semibold text-slate-200"
            >
              Select All Filtered ({selectableFiltered.length})
            </button>
            <button
              type="button"
              onClick={() => setAttrAuditSelectedSkus({})}
              className="px-2.5 py-1 rounded-lg bg-slate-800 hover:bg-slate-700 text-[11px] font-semibold text-slate-300"
            >
              Clear
            </button>
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          {typeOpts.map((tp) => {
            const active = attrAuditTypeFilter === tp;
            const isUnmatched = tp === 'Unmatched Parallel';
            return (
              <button
                key={tp}
                type="button"
                data-testid={isUnmatched ? 'attr-audit-unmatched-chip' : undefined}
                onClick={() => setAttrAuditTypeFilter(tp)}
                className={`px-2.5 py-1 rounded-full text-[11px] font-bold border transition-colors ${
                  active
                    ? isUnmatched
                      ? 'bg-orange-700 border-orange-400 text-white'
                      : 'bg-teal-700 border-teal-400 text-white'
                    : isUnmatched
                      ? 'bg-orange-950/50 border-orange-700/70 text-orange-200 hover:bg-orange-900/70'
                      : 'bg-slate-950 border-slate-700 text-slate-300 hover:bg-slate-800'
                }`}
              >
                {isUnmatched ? `⚠️ Unmatched Parallel${unmatchedCount ? ` (${unmatchedCount})` : ''}` : tp}
              </button>
            );
          })}
        </div>
      </div>

      {filteredMismatches.length === 0 ? (
        <div className="p-8 rounded-2xl bg-emerald-950/30 border border-emerald-700/60 text-center text-emerald-200 font-semibold text-xs">
          {attrAuditData ? '✅ No mismatches match the current filter.' : 'Click "Run Audit" above to scan inventory attributes against checklists.'}
        </div>
      ) : (
        <div className="overflow-x-auto rounded-2xl border border-slate-800 bg-slate-950/80">
          <table className="w-full text-left text-xs">
            <thead className="bg-slate-950 text-slate-400 border-b border-slate-800">
              <tr>
                <th className="p-2.5">Fix</th>
                <th className="p-2.5">SKU</th>
                <th className="p-2.5">Card</th>
                <th className="p-2.5">Field Diffs (Current → Checklist)</th>
                <th className="p-2.5 text-right">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-800/80">
              {filteredMismatches.map((m) => {
                const isUnmatched = isUnmatchedParallelRow(m);
                return (
                  <tr key={m.sku} className={`hover:bg-slate-900/60 ${isUnmatched ? 'bg-orange-950/15' : ''}`}>
                    <td className="p-2.5">
                      <input
                        type="checkbox"
                        disabled={isUnmatched}
                        title={isUnmatched ? 'Unmatched parallels must be reviewed manually in Deep-Dive' : 'Select for bulk fix'}
                        checked={!isUnmatched && Boolean(attrAuditSelectedSkus[m.sku])}
                        onChange={(e) => setAttrAuditSelectedSkus((p) => ({ ...p, [m.sku]: e.target.checked }))}
                      />
                    </td>
                    <td className="p-2.5 font-mono text-sky-300 font-bold whitespace-nowrap">{m.sku}</td>
                    <td className="p-2.5 text-slate-200">
                      <div className="font-semibold">{m.set} • #{m.card_number} {m.player}</div>
                      <div className="text-[11px] text-slate-400 flex flex-wrap items-center gap-1.5 mt-0.5">
                        <span>[{m.subset}]</span>
                        {isUnmatched && (
                          <span className="px-1.5 py-0.5 rounded bg-orange-950/90 border border-orange-500/80 text-orange-200 font-bold text-[10px]">
                            ⚠️ Unmatched Parallel — Review Manually
                          </span>
                        )}
                      </div>
                    </td>
                    <td className="p-2.5 font-mono text-[11px] space-y-0.5">
                      {isUnmatched && (!m.diffs || Object.keys(m.diffs).length === 0) ? (
                        <div className="text-orange-200/90 font-sans">
                          {m.reason || m.message || 'Subset/Parallel did not match an entry in this set checklist. Open Deep-Dive to pick the correct parallel.'}
                        </div>
                      ) : (
                        Object.entries(m.diffs || {}).map(([fld, d]) => (
                          <div key={fld}>
                            <span className="text-slate-400">{fld}:</span>{' '}
                            <span className="text-rose-300">{String(d.current ?? '') || '""'}</span>{' '}
                            &rarr;{' '}
                            <span className="text-emerald-300 font-bold">{String(d.checklist ?? '') || '""'}</span>
                          </div>
                        ))
                      )}
                    </td>
                    <td className="p-2.5 text-right whitespace-nowrap">
                      <div className="inline-flex items-center gap-1.5">
                        <button
                          type="button"
                          onClick={() => keepAsManualOverride(m)}
                          className="px-2 py-1 rounded-lg bg-amber-950/80 hover:bg-amber-900 border border-amber-600/70 text-amber-200 text-[11px] font-bold"
                        >
                          🛡️ Keep as Manual Override
                        </button>
                        <button
                          type="button"
                          onClick={() => onOpenDeepDive(m.sku, currentFilterState)}
                          className="px-2 py-1 rounded-lg bg-indigo-950/90 hover:bg-indigo-800 border border-indigo-600/70 text-indigo-200 text-[11px] font-bold"
                        >
                          🔬 Deep-Dive
                        </button>
                      </div>
                    </td>
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      )}

      {rawMismatches.length > 0 && (
        <div className="sticky bottom-2 z-20 p-3 rounded-2xl bg-slate-900/95 border border-teal-500/50 shadow-2xl flex flex-wrap items-center justify-between gap-2 backdrop-blur-md">
          <span className="text-xs text-slate-300 font-semibold">
            Selected: <span className="text-white font-mono">{totalSelectedCount}</span> SKU(s) ({selectedFilteredCount} in current filter)
            {unmatchedCount > 0 && (
              <span className="ml-2 text-orange-300 text-[11px]">
                ({unmatchedCount} unmatched excluded from bulk apply)
              </span>
            )}
          </span>
          <button
            type="button"
            disabled={attrAuditApplying || totalSelectedCount === 0}
            onClick={() => applyAttrAuditFixes(false)}
            className="px-4 py-2 rounded-xl bg-emerald-600 hover:bg-emerald-500 disabled:opacity-50 text-white font-extrabold text-xs"
          >
            {attrAuditApplying ? '⏳ Applying Fixes...' : `✅ Apply Selected Fixes (${totalSelectedCount})`}
          </button>
        </div>
      )}
    </div>
  );
}

export default AttributeAuditWorkspace;
