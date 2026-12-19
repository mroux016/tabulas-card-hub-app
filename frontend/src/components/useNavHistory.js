const getReact = () => (typeof window !== 'undefined' && window.React ? window.React : React);

const DEFAULT_PAGE_LABELS = {
  dashboard: 'Dashboard',
  inventory: 'Inventory',
  inventory_editor: 'Editor',
  attribute_audit: 'Attribute Audit',
  redundant_subsets: 'Redundant Subsets',
  values_comps: 'Values & Comps',
  checklist_builder: 'Checklist Builder',
  grading_engine: 'Grading Engine',
  grading_inspector: 'Grading Inspector',
  live_monitor: 'Live Monitor',
  scan_batches: 'Scan Batches',
  general_settings: 'Settings',
  dev_tools: 'Dev Tools',
  sales_tracker: 'Sales Tracker',
  listing_studio: 'Listing Studio',
  ebay_listings: 'eBay Listings',
  collection_tracker: 'Collection Tracker',
  expenses: 'Expenses',
  archive: 'Archive',
};

function readScrollPosition(getScrollTop) {
  if (typeof getScrollTop === 'function') {
    try {
      const val = getScrollTop();
      if (typeof val === 'number' && !Number.isNaN(val)) return val;
    } catch (_) {}
  }
  if (typeof window !== 'undefined') {
    return window.scrollY || window.pageYOffset || document.documentElement?.scrollTop || 0;
  }
  return 0;
}

function restoreScrollPosition(top, setScrollTop) {
  const y = Math.max(0, Number(top) || 0);
  if (typeof requestAnimationFrame === 'function') {
    requestAnimationFrame(() => {
      if (typeof setScrollTop === 'function') {
        try { setScrollTop(y); return; } catch (_) {}
      }
      if (typeof window !== 'undefined') {
        try { window.scrollTo(0, y); } catch (_) {}
      }
    });
  } else if (typeof window !== 'undefined') {
    try { window.scrollTo(0, y); } catch (_) {}
  }
}

export function useNavHistory({
  initialPage = 'dashboard',
  maxEntries = 50,
  pageLabels = {},
  getScrollTop = null,
  setScrollTop = null,
  onPageChange = null,
} = {}) {
  const R = getReact();
  const { useState, useCallback, useRef, useMemo } = R;

  const mergedLabels = useMemo(
    () => Object.assign({}, DEFAULT_PAGE_LABELS, pageLabels || {}),
    [pageLabels]
  );

  const [activePage, setActivePageRaw] = useState(initialPage);
  const [historyStack, setHistoryStack] = useState([]);
  const [currentParams, setCurrentParams] = useState(null);
  const [restoredFilterState, setRestoredFilterState] = useState(null);

  const activePageRef = useRef(activePage);
  activePageRef.current = activePage;
  const currentParamsRef = useRef(currentParams);
  currentParamsRef.current = currentParams;
  const historyStackRef = useRef(historyStack);
  historyStackRef.current = historyStack;

  const getLabel = useCallback(
    (pageId) => mergedLabels[pageId] || String(pageId || 'Inventory').replace(/_/g, ' '),
    [mergedLabels]
  );

  const navigateTo = useCallback(
    (nextPage, ctx = {}) => {
      const target = typeof nextPage === 'function' ? nextPage(activePageRef.current) : nextPage;
      if (!target) return;
      const prevPage = activePageRef.current;

      if (ctx && ctx.replace) {
        activePageRef.current = target;
        setActivePageRaw(target);
        setCurrentParams(ctx.params || null);
        if (typeof onPageChange === 'function') onPageChange(target, ctx.params || null);
        return;
      }

      if (target === prevPage) {
        if (ctx && ctx.params !== undefined) {
          setCurrentParams(ctx.params);
        }
        return;
      }

      const prevEntry = {
        page: prevPage,
        params: ctx && ctx.fromParams !== undefined ? ctx.fromParams : currentParamsRef.current,
        filterState: ctx && ctx.filterState !== undefined ? ctx.filterState : null,
        scrollTop:
          ctx && typeof ctx.scrollTop === 'number'
            ? ctx.scrollTop
            : readScrollPosition(getScrollTop),
        label: (ctx && ctx.fromLabel) || getLabel(prevPage),
        timestamp: Date.now(),
      };

      const prev = historyStackRef.current;
      let next = prev.length > 0 && prev[prev.length - 1].page === prevEntry.page
        ? [...prev.slice(0, -1), prevEntry]
        : [...prev, prevEntry];
      if (next.length > maxEntries) {
        next = next.slice(next.length - maxEntries);
      }
      historyStackRef.current = next;
      setHistoryStack(next);

      activePageRef.current = target;
      setActivePageRaw(target);
      setCurrentParams((ctx && ctx.params) || null);
      if (typeof onPageChange === 'function') onPageChange(target, (ctx && ctx.params) || null);
    },
    [getLabel, getScrollTop, maxEntries, onPageChange]
  );

  const navigateBack = useCallback(
    (fallback = 'inventory') => {
      const prev = historyStackRef.current;
      const targetEntry = prev.length > 0 ? prev[prev.length - 1] : null;
      if (prev.length > 0) {
        const next = prev.slice(0, -1);
        historyStackRef.current = next;
        setHistoryStack(next);
      }

      if (targetEntry && targetEntry.page) {
        activePageRef.current = targetEntry.page;
        setActivePageRaw(targetEntry.page);
        setCurrentParams(targetEntry.params || null);
        if (targetEntry.filterState !== null && targetEntry.filterState !== undefined) {
          setRestoredFilterState({
            page: targetEntry.page,
            filterState: targetEntry.filterState,
            nonce: Date.now(),
          });
        }
        restoreScrollPosition(targetEntry.scrollTop || 0, setScrollTop);
        if (typeof onPageChange === 'function') {
          onPageChange(targetEntry.page, targetEntry.params || null);
        }
        return targetEntry;
      }

      activePageRef.current = fallback;
      setActivePageRaw(fallback);
      setCurrentParams(null);
      if (typeof onPageChange === 'function') onPageChange(fallback, null);
      return null;
    },
    [onPageChange, setScrollTop]
  );

  const setActivePage = useCallback(
    (nextPage, opts) => {
      if (opts && opts.replace) {
        navigateTo(nextPage, { replace: true, params: opts.params || null });
      } else {
        navigateTo(nextPage, opts || {});
      }
    },
    [navigateTo]
  );

  const consumeRestoredFilterState = useCallback((pageId) => {
    setRestoredFilterState((prev) => {
      if (!prev) return null;
      if (!pageId || prev.page === pageId) return null;
      return prev;
    });
  }, []);

  const backTarget = historyStack.length > 0 ? historyStack[historyStack.length - 1] : null;
  const backLabel = backTarget ? `← Back to ${backTarget.label || getLabel(backTarget.page)}` : '← Back';
  const canGoBack = historyStack.length > 0;

  return {
    activePage,
    setActivePage,
    navigateTo,
    navigateBack,
    backTarget,
    backLabel,
    canGoBack,
    currentParams,
    restoredFilterState,
    consumeRestoredFilterState,
    historyStack,
  };
}

export default useNavHistory;
