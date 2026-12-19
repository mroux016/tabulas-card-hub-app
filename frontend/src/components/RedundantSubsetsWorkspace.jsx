export function RedundantSubsetsWorkspace({
  skin = {},
  subsetCleanupData,
  subsetCleanupLatestTs,
  subsetCleanupScopeMode,
  setSubsetCleanupScopeMode,
  subsetCleanupScopeSet,
  setSubsetCleanupScopeSet,
  subsetCleanupLoading,
  subsetCleanupNotice,
  subsetCleanupSetFilter,
  setSubsetCleanupSetFilter,
  subsetCleanupSearch,
  setSubsetCleanupSearch,
  subsetCleanupSelected,
  setSubsetCleanupSelected,
  subsetCleanupApplying,
  uniqueInvSets = [],
  liveInlineTasks = [],
  runSubsetCleanupScan,
  handleCancelBackgroundTask,
  applySubsetCleanupSelected,
  formatLocalTimestampWithUtc,
  onBack,
  backLabel = '← Back to Checklist Builder',
}) {
  const rawDiffs = Array.isArray(subsetCleanupData?.diffs) ? subsetCleanupData.diffs : [];
  const activeCleanupTask = (Array.isArray(liveInlineTasks) ? liveInlineTasks : []).find(
    (t) => t && t.job_type === 'cleanup_redundant_subsets' && ['RUNNING', 'STARTING'].includes(String(t.status || '').toUpperCase())
  );
  const setOpts = Array.from(new Set(rawDiffs.map((d) => d.set_name).filter(Boolean))).sort();
  const qLow = String(subsetCleanupSearch || '').trim().toLowerCase();
  const filteredDiffs = rawDiffs.filter((d) => {
    if (subsetCleanupSetFilter !== 'All' && d.set_name !== subsetCleanupSetFilter) return false;
    if (qLow) {
      const blob = `${d.set_name || ''} ${d.old_subset || ''} ${d.new_subset || ''}`.toLowerCase();
      if (!blob.includes(qLow)) return false;
    }
    return true;
  });
  const selectedCount = rawDiffs.filter((d) => subsetCleanupSelected[`${d.set_name}::${d.old_subset}`]).length;

  const formatTs = (ts) => {
    if (!ts) return '';
    if (typeof formatLocalTimestampWithUtc === 'function') {
      return formatLocalTimestampWithUtc(ts)?.local || String(ts);
    }
    return String(ts);
  };

  return (
    <div data-testid="redundant-subsets-workspace" className="space-y-4 pb-16">
      <div className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex items-center gap-3">
          <button
            type="button"
            onClick={() => (typeof onBack === 'function' ? onBack() : null)}
            className="px-3 py-1.5 rounded-xl bg-slate-800 hover:bg-slate-700 border border-slate-700 text-xs font-bold text-slate-200"
          >
            {backLabel || '← Back to Checklist Builder'}
          </button>
          <div>
            <h2 className="text-lg font-extrabold text-fuchsia-200">🧹 Redundant Subset Prefix Cleanup Workspace</h2>
            <p className="text-xs text-slate-400">
              Strips redundant set-name prefixes while protecting retro insert years &amp; skipping collisions.
              {subsetCleanupLatestTs ? ` • Last scan: ${formatTs(subsetCleanupLatestTs)}` : ''}
            </p>
          </div>
        </div>
        <div className="flex flex-wrap items-center gap-2">
          <select
            value={subsetCleanupScopeMode}
            onChange={(e) => setSubsetCleanupScopeMode(e.target.value)}
            className="bg-slate-950 border border-slate-700 rounded-xl px-2.5 py-1.5 text-xs text-slate-200"
          >
            <option value="all">Scope: All Checklists</option>
            <option value="sets">Scope: Specific Set</option>
          </select>
          {subsetCleanupScopeMode === 'sets' && (
            <select
              value={subsetCleanupScopeSet}
              onChange={(e) => setSubsetCleanupScopeSet(e.target.value)}
              className="bg-slate-950 border border-slate-700 rounded-xl px-2.5 py-1.5 text-xs text-slate-200 max-w-[220px]"
            >
              <option value="">Select Set...</option>
              {uniqueInvSets.map((s) => <option key={s} value={s}>{s}</option>)}
            </select>
          )}
          <button
            type="button"
            disabled={subsetCleanupLoading || Boolean(activeCleanupTask)}
            onClick={() => runSubsetCleanupScan()}
            className="px-3.5 py-1.5 rounded-xl bg-fuchsia-700 hover:bg-fuchsia-600 disabled:opacity-50 text-white text-xs font-bold"
          >
            {activeCleanupTask || subsetCleanupLoading ? '⏳ Scanning...' : '🔄 Scan Subsets'}
          </button>
        </div>
      </div>

      {activeCleanupTask && (
        <div className="p-3 rounded-2xl bg-fuchsia-950/40 border border-fuchsia-500/50 space-y-2 text-xs">
          <div className="flex items-center justify-between gap-2">
            <span className="font-bold text-fuchsia-200">
              ⏳ {activeCleanupTask.title} ({activeCleanupTask.current || 0}/{activeCleanupTask.total || 0} sets • {activeCleanupTask.percent || 0}%)
            </span>
            <button
              type="button"
              onClick={() => handleCancelBackgroundTask(activeCleanupTask.run_id || activeCleanupTask.task_id)}
              className="px-2.5 py-1 rounded-lg bg-rose-800 hover:bg-rose-700 text-white text-[11px] font-bold"
            >
              ⏹ Cancel
            </button>
          </div>
          <div className="w-full h-1.5 bg-slate-900 rounded-full overflow-hidden">
            <div className="h-full bg-fuchsia-400 transition-all" style={{ width: `${activeCleanupTask.percent || 0}%` }} />
          </div>
          <div className="font-mono text-[11px] text-slate-300 truncate">{activeCleanupTask.detail || 'Scanning...'}</div>
        </div>
      )}

      {subsetCleanupNotice && !activeCleanupTask && (
        <div className="p-2.5 rounded-xl bg-sky-950/50 border border-sky-700/60 text-xs text-sky-200">{subsetCleanupNotice}</div>
      )}

      <div className={`${skin.cardBg || 'bg-slate-900/80'} border ${skin.border || 'border-slate-800'} rounded-2xl p-3 flex flex-wrap items-center gap-2 text-xs`}>
        <span className="px-2 py-0.5 rounded bg-slate-950 border border-slate-700 text-slate-200 font-semibold">
          Sets Affected: {subsetCleanupData?.sets_affected || 0} / {subsetCleanupData?.sets_scanned || 0}
        </span>
        <span className="px-2 py-0.5 rounded bg-emerald-950/70 border border-emerald-700 text-emerald-300 font-semibold">
          Checklist Rows: {subsetCleanupData?.total_checklist_rows || 0}
        </span>
        <span className="px-2 py-0.5 rounded bg-sky-950/70 border border-sky-700 text-sky-300 font-semibold">
          Inventory SKUs: {subsetCleanupData?.total_inventory_skus || 0}
        </span>
        <span className="px-2 py-0.5 rounded bg-violet-950/70 border border-violet-700 text-violet-300 font-semibold">
          Batch Rows: {subsetCleanupData?.total_batch_rows || 0}
        </span>
        <span className="px-2 py-0.5 rounded bg-cyan-950/70 border border-cyan-700 text-cyan-300 font-semibold">
          Ref Images: {subsetCleanupData?.total_ref_images || 0}
        </span>
        {(subsetCleanupData?.collisions_skipped || 0) > 0 && (
          <span className="px-2 py-0.5 rounded bg-amber-950/70 border border-amber-700 text-amber-300 font-semibold">
            Collisions Skipped: {subsetCleanupData.collisions_skipped}
          </span>
        )}
        <select
          value={subsetCleanupSetFilter}
          onChange={(e) => setSubsetCleanupSetFilter(e.target.value)}
          className="bg-slate-950 border border-slate-700 rounded-xl px-2.5 py-1 text-xs text-slate-200 max-w-[220px]"
        >
          <option value="All">All Sets ({setOpts.length})</option>
          {setOpts.map((s) => <option key={s} value={s}>{s}</option>)}
        </select>
        <input
          value={subsetCleanupSearch}
          onChange={(e) => setSubsetCleanupSearch(e.target.value)}
          placeholder="Filter set or subset..."
          className="bg-slate-950 border border-slate-700 rounded-xl px-3 py-1 text-xs text-slate-200 min-w-[180px]"
        />
        <div className="ml-auto flex items-center gap-1.5">
          <button
            type="button"
            onClick={() => {
              setSubsetCleanupSelected((prev) => {
                const next = { ...prev };
                filteredDiffs.forEach((d) => { next[`${d.set_name}::${d.old_subset}`] = true; });
                return next;
              });
            }}
            className="px-2.5 py-1 rounded-lg bg-slate-800 hover:bg-slate-700 text-[11px] font-semibold text-slate-200"
          >
            Select All Filtered ({filteredDiffs.length})
          </button>
          <button
            type="button"
            onClick={() => setSubsetCleanupSelected({})}
            className="px-2.5 py-1 rounded-lg bg-slate-800 hover:bg-slate-700 text-[11px] font-semibold text-slate-300"
          >
            Clear
          </button>
        </div>
      </div>

      {filteredDiffs.length === 0 ? (
        <div className="p-8 rounded-2xl bg-emerald-950/30 border border-emerald-700/60 text-center text-emerald-200 font-semibold text-xs">
          {subsetCleanupData ? '✅ All scanned checklists already have clean subset names!' : 'Click "Scan Subsets" above to check for redundant set prefixes.'}
        </div>
      ) : (
        <div className="space-y-1.5">
          {filteredDiffs.map((d) => {
            const dk = `${d.set_name}::${d.old_subset}`;
            const checked = Boolean(subsetCleanupSelected[dk]);
            return (
              <label
                key={dk}
                className="flex items-start gap-2.5 p-3 rounded-xl bg-slate-900/80 border border-slate-800 hover:border-slate-700 cursor-pointer text-xs"
              >
                <input
                  type="checkbox"
                  checked={checked}
                  onChange={(e) => setSubsetCleanupSelected((prev) => ({ ...prev, [dk]: e.target.checked }))}
                  className="mt-0.5"
                />
                <div className="flex-1 min-w-0">
                  <div className="font-bold text-slate-200 truncate">{d.set_name}</div>
                  <div className="font-mono text-[11px] flex flex-wrap items-center gap-1.5 mt-0.5">
                    <span className="text-rose-300 line-through">{d.old_subset}</span>
                    <span className="text-slate-500">→</span>
                    <span className="text-emerald-300 font-bold">{d.new_subset}</span>
                  </div>
                  <div className="text-[10.5px] text-slate-400 mt-1 flex flex-wrap gap-3">
                    <span>Checklist: {d.checklist_rows_affected}</span>
                    <span>Inventory: {d.inventory_skus_affected}</span>
                    <span>Batches: {d.batch_rows_affected}</span>
                    <span>Refs: {d.ref_images_affected}</span>
                    {d.collisions_skipped > 0 && <span className="text-amber-300">Collisions Skipped: {d.collisions_skipped}</span>}
                  </div>
                </div>
              </label>
            );
          })}
        </div>
      )}

      {rawDiffs.length > 0 && (
        <div className="sticky bottom-2 z-20 p-3 rounded-2xl bg-slate-900/95 border border-fuchsia-500/50 shadow-2xl flex flex-wrap items-center justify-between gap-2 backdrop-blur-md">
          <span className="text-xs text-slate-300 font-semibold">
            Selected: <span className="text-white font-mono">{selectedCount}</span> subset cleanup(s)
          </span>
          <button
            type="button"
            disabled={subsetCleanupApplying || selectedCount === 0}
            onClick={applySubsetCleanupSelected}
            className="px-4 py-2 rounded-xl bg-emerald-600 hover:bg-emerald-500 disabled:opacity-50 text-white font-extrabold text-xs"
          >
            {subsetCleanupApplying ? '⏳ Applying Cleanup...' : `🧹 Apply Selected Cleanups (${selectedCount})`}
          </button>
        </div>
      )}
    </div>
  );
}

export default RedundantSubsetsWorkspace;
