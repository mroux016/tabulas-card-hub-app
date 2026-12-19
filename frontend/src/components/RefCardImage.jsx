const getReact = () => (typeof window !== 'undefined' && window.React ? window.React : React);

function parseTemplateThumbUrl(src, thumbWidth) {
  const raw = String(src || '').trim();
  if (!raw || raw.startsWith('data:') || raw.startsWith('blob:')) {
    return null;
  }
  const marker = '/static/templates/';
  const idx = raw.indexOf(marker);
  if (idx === -1) return null;

  const origin = idx > 0 ? raw.slice(0, idx) : '';
  const after = raw.slice(idx + marker.length);
  const pathOnly = after.split('?')[0].split('#')[0];
  if (!pathOnly) return null;

  let decodedPath = pathOnly;
  try {
    decodedPath = decodeURIComponent(pathOnly);
  } catch (_) {}

  const w = Math.max(40, Math.min(2048, Number(thumbWidth) || 240));
  return `${origin}/api/templates/thumb?path=${encodeURIComponent(decodedPath)}&w=${w}`;
}

export function RefCardImage({
  src,
  alt = '',
  className = '',
  thumbWidth = 240,
  upgradeFull = true,
  eager = false,
  style = {},
  onError = null,
  onClick = null,
  title = '',
}) {
  const R = getReact();
  const { useState, useEffect, useMemo } = R;

  const rawSrc = String(src || '').trim();
  const thumbUrl = useMemo(
    () => parseTemplateThumbUrl(rawSrc, thumbWidth),
    [rawSrc, thumbWidth]
  );

  const [thumbFailed, setThumbFailed] = useState(false);
  const [fullLoaded, setFullLoaded] = useState(false);

  useEffect(() => {
    setThumbFailed(false);
    setFullLoaded(false);
  }, [rawSrc, thumbUrl]);

  useEffect(() => {
    if (!thumbUrl || !upgradeFull || thumbFailed || !rawSrc) return undefined;
    let cancelled = false;
    const img = new Image();
    img.decoding = 'async';
    img.onload = () => {
      if (!cancelled) setFullLoaded(true);
    };
    img.onerror = () => {
      // Keep thumbnail visible if full-res fails to preload
    };
    img.src = rawSrc;
    return () => {
      cancelled = true;
    };
  }, [rawSrc, thumbUrl, upgradeFull, thumbFailed]);

  if (!rawSrc) return null;

  const useThumb = Boolean(thumbUrl && !thumbFailed);
  const displaySrc = useThumb && !fullLoaded ? thumbUrl : rawSrc;
  const mergedStyle = Object.assign(
    {},
    style || {},
    useThumb
      ? {
          transition: 'opacity 180ms ease-in-out',
          opacity: fullLoaded ? 1 : 0.98,
        }
      : null
  );

  const handleError = (e) => {
    if (useThumb && !fullLoaded && !thumbFailed) {
      setThumbFailed(true);
      return;
    }
    if (typeof onError === 'function') {
      onError(e);
    }
  };

  return R.createElement('img', {
    src: displaySrc,
    alt,
    className,
    style: mergedStyle,
    loading: eager ? 'eager' : 'lazy',
    decoding: 'async',
    onError: handleError,
    onClick: typeof onClick === 'function' ? onClick : undefined,
    title: title || undefined,
  });
}

export default RefCardImage;
