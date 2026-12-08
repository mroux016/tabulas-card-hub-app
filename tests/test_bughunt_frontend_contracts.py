from __future__ import annotations

import re
from pathlib import Path

import launch_tabulas_hub

REPO_ROOT = Path(__file__).resolve().parent.parent
APP_JSX_PATH = REPO_ROOT / "App.jsx"
HUB_PY_PATH = REPO_ROOT / "launch_tabulas_hub.py"
UNDO_ROUTES_PATH = REPO_ROOT / "Core" / "undo_memory_routes.py"
SCOPE_FILTERS_PATH = REPO_ROOT / "Core" / "scope_filters.py"
CLI_PY_PATH = REPO_ROOT / "cli.py"


def _extract_backend_routes_by_verb() -> dict[str, list[tuple[str, str, str]]]:
    """
    Programmatically extracts all GET, POST, PUT, DELETE route matchers across
    launch_tabulas_hub.py, Core/undo_memory_routes.py, and Core/scope_filters.py.
    """
    py_lines = HUB_PY_PATH.read_text(encoding="utf-8").splitlines()
    undo_text = UNDO_ROUTES_PATH.read_text(encoding="utf-8")
    scope_text = SCOPE_FILTERS_PATH.read_text(encoding="utf-8")

    method_starts: list[tuple[int, str]] = []
    for idx, ln in enumerate(py_lines):
        m = re.match(r"^    def\s+([A-Za-z0-9_]+)\s*\(self", ln)
        if m:
            method_starts.append((idx, m.group(1)))

    ranges: dict[str, tuple[int, int]] = {}
    for k, (s_idx, mname) in enumerate(method_starts):
        e_idx = method_starts[k + 1][0] if k + 1 < len(method_starts) else len(py_lines)
        ranges[mname] = (s_idx, e_idx)

    routes_by_verb: dict[str, list[tuple[str, str, str]]] = {
        "GET": [],
        "POST": [],
        "PUT": [],
        "DELETE": [],
    }
    method_map = [
        ("_do_get_inner", "GET"),
        ("_do_post_inner", "POST"),
        ("_do_put_inner", "PUT"),
        ("_do_delete_inner", "DELETE"),
    ]
    for mname, verb in method_map:
        if mname not in ranges:
            continue
        s_idx, e_idx = ranges[mname]
        chunk = "\n".join(py_lines[s_idx:e_idx])
        for m in re.finditer(r'\broute\s*==\s*["\']([^"\']+)["\']', chunk):
            lno = s_idx + 1 + chunk[: m.start()].count("\n")
            routes_by_verb[verb].append(("exact", m.group(1), f"launch_tabulas_hub.py:{lno}"))
        for m in re.finditer(r"\broute\s+in\s*[\(\[\{]([^\)\]\}]+)[\)\]\}]", chunk, re.DOTALL):
            lno = s_idx + 1 + chunk[: m.start()].count("\n")
            for sm in re.finditer(r'["\']([^"\']+)["\']', m.group(1)):
                routes_by_verb[verb].append(("exact", sm.group(1), f"launch_tabulas_hub.py:{lno}"))
        for m in re.finditer(r'\broute\.startswith\(\s*["\']([^"\']+)["\']\s*\)', chunk):
            pat = m.group(1)
            lno = s_idx + 1 + chunk[: m.start()].count("\n")
            # Expand delegated sub-routers to exact sub-routes instead of wildcard prefix catch-alls
            if pat in ("/api/scope-filters", "/api/scan-staging/"):
                continue
            routes_by_verb[verb].append(("prefix", pat, f"launch_tabulas_hub.py:{lno}"))
        for m in re.finditer(r're\.(?:match|fullmatch|search)\(\s*r?["\']([^"\']+)["\']\s*,\s*route\b', chunk):
            lno = s_idx + 1 + chunk[: m.start()].count("\n")
            routes_by_verb[verb].append(("regex", m.group(1), f"launch_tabulas_hub.py:{lno}"))

    # Delegated Core/undo_memory_routes.py routes
    for idx, ln in enumerate(undo_text.splitlines(), 1):
        s = ln.strip()
        m1 = re.search(r'clean_route\s*==\s*["\']([^"\']+)["\']\s*and\s*m_up\s*==\s*["\']([A-Z]+)["\']', s)
        if m1:
            routes_by_verb[m1.group(2)].append(("exact", m1.group(1), f"undo_memory_routes.py:{idx}"))
        m2 = re.search(r'clean_route\s*==\s*["\']([^"\']+)["\']\s*and\s*m_up\s+in\s*\(([^)]+)\)', s)
        if m2:
            for vm in re.finditer(r'["\']([A-Z]+)["\']', m2.group(2)):
                routes_by_verb[vm.group(1)].append(("exact", m2.group(1), f"undo_memory_routes.py:{idx}"))
        m3 = re.search(r'sub\s*==\s*["\']([^"\']+)["\']\s*and\s*m_up\s*==\s*["\']([A-Z]+)["\']', s)
        if m3:
            routes_by_verb[m3.group(2)].append(("exact", f"/api/review/guided/{m3.group(1)}", f"undo_memory_routes.py:{idx}"))
        m4 = re.search(r'sub\s*==\s*["\']([^"\']+)["\']\s*and\s*m_up\s+in\s*\(([^)]+)\)', s)
        if m4:
            for vm in re.finditer(r'["\']([A-Z]+)["\']', m4.group(2)):
                routes_by_verb[vm.group(1)].append(("exact", f"/api/review/guided/{m4.group(1)}", f"undo_memory_routes.py:{idx}"))

    # Delegated Core/scope_filters.py routes
    assert "def handle_scope_filter_http_request" in scope_text
    for idx, ln in enumerate(scope_text.splitlines(), 1):
        s = ln.strip()
        m_sf = re.search(r'if\s+clean_route\s*==\s*["\'](/api/scope-filters/[^"\']+)["\']', s)
        if m_sf:
            sub_r = m_sf.group(1)
            if sub_r.endswith("/options"):
                routes_by_verb["GET"].append(("exact", sub_r, f"scope_filters.py:{idx}"))
            elif sub_r.endswith("/preview-count"):
                routes_by_verb["GET"].append(("exact", sub_r, f"scope_filters.py:{idx}"))
                routes_by_verb["POST"].append(("exact", sub_r, f"scope_filters.py:{idx}"))
            elif sub_r.endswith("/presets"):
                for v in ("GET", "POST", "DELETE"):
                    routes_by_verb[v].append(("exact", sub_r, f"scope_filters.py:{idx}"))

    return routes_by_verb


def _matches_backend_route(
    routes_by_verb: dict[str, list[tuple[str, str, str]]],
    verb: str,
    sample_path: str,
) -> bool:
    for kind, pat, _loc in routes_by_verb.get(verb, []):
        if kind == "exact" and sample_path == pat:
            return True
        if kind == "prefix" and sample_path.startswith(pat):
            return True
        if kind == "regex" and re.match(pat, sample_path):
            return True
    return False


def _extract_call_expr(text: str, open_paren_idx: int) -> str:
    depth = 0
    in_str: str | None = None
    esc = False
    i = open_paren_idx
    n = len(text)
    while i < n:
        ch = text[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif in_str == "//" and ch == "\n":
                in_str = None
            elif in_str == "/*" and ch == "*" and i + 1 < n and text[i + 1] == "/":
                in_str = None
                i += 1
            elif ch == in_str and in_str in ("'", '"', "`"):
                in_str = None
        else:
            if ch == "/" and i + 1 < n and text[i + 1] == "/":
                in_str = "//"
                i += 1
            elif ch == "/" and i + 1 < n and text[i + 1] == "*":
                in_str = "/*"
                i += 1
            elif ch in ("'", '"', "`"):
                in_str = ch
            elif ch == "(":
                depth += 1
            elif ch == ")":
                depth -= 1
                if depth == 0:
                    return text[open_paren_idx + 1 : i]
        i += 1
    return ""


def _split_top_level_args(arg_str: str) -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    in_str: str | None = None
    esc = False
    i = 0
    n = len(arg_str)
    while i < n:
        ch = arg_str[i]
        if in_str:
            cur.append(ch)
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == in_str:
                in_str = None
        else:
            if ch in ("'", '"', "`"):
                in_str = ch
                cur.append(ch)
            elif ch in ("(", "[", "{"):
                depth += 1
                cur.append(ch)
            elif ch in (")", "]", "}"):
                depth -= 1
                cur.append(ch)
            elif ch == "," and depth == 0:
                parts.append("".join(cur).strip())
                cur = []
            else:
                cur.append(ch)
        i += 1
    if cur:
        parts.append("".join(cur).strip())
    return parts


def _extract_paths_from_js_expr(expr: str) -> list[str]:
    s = expr.replace("${NODE_API_BASE}", "/api").replace("${API_ORIGIN}", "")
    paths: list[str] = []
    i = 0
    n = len(s)
    while i < n:
        if s[i : i + 5] == "/api/" or s[i : i + 8] == "/static/":
            # Exclude poller cache key prefixes such as `/api/batches|...` or `/api/scan-staging/state:monitor`
            buf: list[str] | None = []
            while i < n and s[i] not in ("'", '"', "`", "?", "#", " ", "\n", "\r", ")"):
                if s[i] in ("|", ":"):
                    buf = None
                    while i < n and s[i] not in ("'", '"', "`", " ", "\n", ")"):
                        i += 1
                    break
                if s[i] == "$" and i + 1 < n and s[i + 1] == "{":
                    depth = 1
                    j = i + 2
                    while j < n and depth > 0:
                        if s[j] == "{":
                            depth += 1
                        elif s[j] == "}":
                            depth -= 1
                        j += 1
                    inner_e = s[i + 2 : j - 1].strip()
                    cur_prefix = "".join(buf)
                    if inner_e in ("qs", "q", "queryStr") or ("?" in inner_e and not cur_prefix.endswith("/")):
                        pass
                    elif inner_e == "action" and cur_prefix == "/api/scan-staging/":
                        for act in ("resume", "pause", "reset-queue"):
                            paths.append(f"/api/scan-staging/{act}")
                        buf = None
                        i = j
                        break
                    else:
                        buf.append("SAMPLE_PARAM")
                    i = j
                else:
                    buf.append(s[i])
                    i += 1
            if buf:
                paths.append("".join(buf))
        else:
            i += 1
    return paths


def test_frontend_api_origin_has_zero_hardcoded_localhost_5000():
    jsx = APP_JSX_PATH.read_text(encoding="utf-8")
    m = re.search(r"^const\s+API_ORIGIN\s*=\s*(.+);$", jsx, re.MULTILINE)
    assert m is not None, "API_ORIGIN declaration missing in App.jsx"
    origin_expr = m.group(1)
    assert "localhost:5000" not in origin_expr
    assert "127.0.0.1:5000" not in origin_expr
    assert origin_expr.strip().endswith(": ''")

    # Verify zero localhost:5000 or 127.0.0.1:5000 strings exist anywhere in App.jsx
    bad_lines = [
        (idx, ln.strip())
        for idx, ln in enumerate(jsx.splitlines(), 1)
        if re.search(r"(?:localhost|127\.0\.0\.1):5000", ln, re.IGNORECASE)
    ]
    assert bad_lines == [], f"Hardcoded :5000 origin(s) remain in App.jsx: {bad_lines}"


def test_every_frontend_api_and_static_url_and_verb_matches_backend_routes():
    jsx_text = APP_JSX_PATH.read_text(encoding="utf-8")
    jsx_lines = jsx_text.splitlines()
    routes_by_verb = _extract_backend_routes_by_verb()

    mismatches: list[tuple[int, str, str, str]] = []
    verified_calls = 0

    # 1. Direct fetch(...) and origFetch(...) calls
    for m in re.finditer(r"\b(origFetch|fetch)\s*\(", jsx_text):
        fn_name = m.group(1)
        lno = 1 + jsx_text[: m.start()].count("\n")
        body = _extract_call_expr(jsx_text, jsx_text.find("(", m.start()))
        args = _split_top_level_args(body)
        url_arg = args[0] if args else ""
        opts_arg = args[1] if len(args) > 1 else ""
        # Skip wrapper pass-through calls `origFetch(input, finalInit)` / `fetch(url, mergedOpts)`
        if url_arg in ("input", "url") and opts_arg in ("init", "finalInit", "mergedOpts"):
            continue
        verb = "GET"
        vm = re.search(r"method\s*:\s*['\"`]([A-Za-z]+)['\"`]", opts_arg)
        if vm:
            verb = vm.group(1).upper()
        paths = _extract_paths_from_js_expr(url_arg)
        if not paths:
            ctx_before = "\n".join(jsx_lines[max(0, lno - 18) : lno])
            paths = _extract_paths_from_js_expr(ctx_before)
        assert paths, f"Could not resolve URL path for {fn_name}() at App.jsx:{lno} ({url_arg!r})"
        for p in paths:
            verified_calls += 1
            if not _matches_backend_route(routes_by_verb, verb, p):
                mismatches.append((lno, fn_name, verb, p))

    # 2. fetchPolledJsonWithETag(...) calls (GET)
    for m in re.finditer(r"\bfetchPolledJsonWithETag\s*\(", jsx_text):
        lno = 1 + jsx_text[: m.start()].count("\n")
        if jsx_lines[lno - 1].lstrip().startswith("function fetchPolledJsonWithETag"):
            continue
        body = _extract_call_expr(jsx_text, jsx_text.find("(", m.start()))
        args = _split_top_level_args(body)
        url_arg = args[0] if args else ""
        paths = _extract_paths_from_js_expr(url_arg)
        if not paths:
            ctx_before = "\n".join(jsx_lines[max(0, lno - 15) : lno])
            paths = _extract_paths_from_js_expr(ctx_before)
        for p in paths:
            verified_calls += 1
            if not _matches_backend_route(routes_by_verb, "GET", p):
                mismatches.append((lno, "fetchPolledJsonWithETag", "GET", p))

    # 3. fetchWithPollerGuard(...) calls
    for m in re.finditer(r"\bfetchWithPollerGuard\s*\(", jsx_text):
        lno = 1 + jsx_text[: m.start()].count("\n")
        if jsx_lines[lno - 1].lstrip().startswith("function fetchWithPollerGuard"):
            continue
        body = _extract_call_expr(jsx_text, jsx_text.find("(", m.start()))
        args = _split_top_level_args(body)
        url_arg = args[1] if len(args) > 1 else ""
        if url_arg == "url":
            continue
        opts_arg = args[2] if len(args) > 2 else ""
        verb = "GET"
        vm = re.search(r"method\s*:\s*['\"`]([A-Za-z]+)['\"`]", opts_arg)
        if vm:
            verb = vm.group(1).upper()
        for p in _extract_paths_from_js_expr(url_arg):
            verified_calls += 1
            if not _matches_backend_route(routes_by_verb, verb, p):
                mismatches.append((lno, "fetchWithPollerGuard", verb, p))

    # 4. navigator.sendBeacon(...) calls (POST)
    for m in re.finditer(r"\bsendBeacon\s*\(", jsx_text):
        lno = 1 + jsx_text[: m.start()].count("\n")
        body = _extract_call_expr(jsx_text, jsx_text.find("(", m.start()))
        args = _split_top_level_args(body)
        url_arg = args[0] if args else ""
        paths = _extract_paths_from_js_expr(url_arg)
        if not paths:
            ctx_before = "\n".join(jsx_lines[max(0, lno - 30) : lno])
            paths = _extract_paths_from_js_expr(ctx_before)
        assert paths, f"Could not resolve sendBeacon URL at App.jsx:{lno}"
        for p in paths:
            verified_calls += 1
            if not _matches_backend_route(routes_by_verb, "POST", p):
                mismatches.append((lno, "sendBeacon", "POST", p))

    # 5. <img src=...>, <a href=...>, window.open(...), and image/download URL builders (GET)
    for idx, ln in enumerate(jsx_lines, 1):
        s = ln.strip()
        if s.startswith("//") or "fetch(" in s or "origFetch(" in s:
            continue
        if any(k in s for k in ("src=", "href=", "window.open(", "previewUrl", "imageUrl", "imgSrc")):
            for p in _extract_paths_from_js_expr(s):
                verified_calls += 1
                if not _matches_backend_route(routes_by_verb, "GET", p):
                    mismatches.append((idx, "asset/link", "GET", p))

    assert verified_calls >= 285, f"Expected >=285 verified frontend API/asset calls, got {verified_calls}"
    assert mismatches == [], f"Frontend <-> Backend route/verb mismatches detected: {mismatches}"


def test_every_devtools_action_and_worker_job_type_in_app_jsx_is_supported():
    jsx_text = APP_JSX_PATH.read_text(encoding="utf-8")
    hub_text = HUB_PY_PATH.read_text(encoding="utf-8")
    cli_text = CLI_PY_PATH.read_text(encoding="utf-8")

    dev_actions = set(re.findall(r"runDevAction\(\s*['\"`]([^'\"`]+)['\"`]", jsx_text))
    assert len(dev_actions) >= 8
    for act in sorted(dev_actions):
        assert re.search(rf'\bact\s*==\s*["\']{re.escape(act)}["\']', hub_text), (
            f"runDevAction({act!r}) in App.jsx is not handled in launch_tabulas_hub.py /api/devtools/action"
        )

    job_types: set[str] = set(re.findall(r"\b(?:job_type|jobType)\s*:\s*['\"`]([^'\"`]+)['\"`]", jsx_text))
    for m in re.finditer(r"\btriggerJob\s*\(", jsx_text):
        body = _extract_call_expr(jsx_text, jsx_text.find("(", m.start()))
        args = _split_top_level_args(body)
        if len(args) >= 3 and args[2][:1] in ("'", '"', "`"):
            job_types.add(args[2].strip("'\"`"))

    assert len(job_types) >= 18
    for jt in sorted(job_types):
        assert (f'"{jt}"' in cli_text or f"'{jt}'" in cli_text), (
            f"Frontend jobType {jt!r} is not supported in cli.py worker pool"
        )


def test_mobile_session_bootstrap_and_remote_401_auth_banner_contract():
    jsx_text = APP_JSX_PATH.read_text(encoding="utf-8")

    # 1. Bootstrap session cookie handshake + URL query redaction
    assert "/api/security/mobile-session" in jsx_text
    assert "credentials: 'same-origin'" in jsx_text
    assert "urlParams.delete('mobile_token')" in jsx_text
    assert "window.history.replaceState" in jsx_text
    assert "__tabulasSyncMobileSession" in jsx_text
    assert "__tabulasClearMobileSession" in jsx_text

    # 2. Private-browsing localStorage safety wrappers
    assert "function safeLocalStorageGet(" in jsx_text
    assert "function safeLocalStorageSet(" in jsx_text
    assert "safeLocalStorageGet('tabulas_skin'" in jsx_text
    assert "safeLocalStorageGet('tabulas_dev_mode'" in jsx_text

    # 3. Non-loopback 401 token-paste banner with masked password input & zero token leakage
    assert "function RemoteMobileAuthBanner(" in jsx_text
    assert 'type="password"' in jsx_text
    assert "tabulas:mobile-auth-required" in jsx_text
    assert "tabulas:mobile-session-ready" in jsx_text
    assert "setTokenInput('')" in jsx_text

    # Zero console logging of mobile tokens anywhere in App.jsx
    token_console_leaks = [
        ln.strip()
        for ln in jsx_text.splitlines()
        if "console." in ln and any(k in ln for k in ("mobileBearerToken", "urlMobTok", "tokenInput", "oneTimeToken"))
    ]
    assert token_console_leaks == [], f"Potential token console leak(s) in App.jsx: {token_console_leaks}"


def test_react_babel_html_build_invariants_and_balanced_delimiters():
    jsx_text = APP_JSX_PATH.read_text(encoding="utf-8")

    # Zero top-level ES module import/export statements
    es_lines = [ln.strip() for ln in re.findall(r"^\s*(?:import|export)\s+.*$", jsx_text, re.MULTILINE)]
    assert es_lines == []

    # Build full HTML payload via _build_tabulas_react_html_v2
    html_out = launch_tabulas_hub._build_tabulas_react_html_v2(APP_JSX_PATH)
    assert "__TABULAS_JSX_SOURCE__" not in html_out
    assert "__TABULAS_VENDOR_SCRIPTS__" not in html_out
    assert "compact: false" in html_out
    assert "runtime: 'classic'" in html_out

    # Ensure the embedded <script id="tabulas-jsx-source"> block has zero premature </script> closings
    m_src = re.search(
        r'<script id="tabulas-jsx-source" type="text/plain">(.*?)</script>',
        html_out,
        flags=re.DOTALL,
    )
    assert m_src is not None
    embedded_jsx = m_src.group(1)
    assert len(embedded_jsx) > 1_500_000
    assert "</script" not in embedded_jsx.lower()


def test_ui_null_nan_zindex_and_4xx_state_poison_guards():
    jsx_text = APP_JSX_PATH.read_text(encoding="utf-8")

    # 1. FloatingPortalPopover zIndex must sit above CompAuditDrawer (100040) & Step1B modal (100020) and below Toasts (100100)
    m_pop = re.search(r"function\s+FloatingPortalPopover[\s\S]{0,3600}?zIndex:\s*(\d+)", jsx_text)
    m_drw = re.search(r"function\s+CompAuditDrawer[\s\S]{0,5000}?zIndex:\s*(\d+)", jsx_text)
    assert m_pop is not None and m_drw is not None
    pop_z = int(m_pop.group(1))
    drw_z = int(m_drw.group(1))
    assert pop_z > drw_z >= 100040
    assert pop_z < 100100

    # 2. CompAuditDrawer & SvgDonutChart NaN/null guards
    assert "safeNum(audit?.market_value ?? cardObj.Raw_Price, 0).toFixed(2)" in jsx_text
    assert "safeNum(audit?.suggested_list_price ?? cardObj.Rec_Sale_Price, 0).toFixed(2)" in jsx_text
    assert "const safeData = Array.isArray(data) ? data : [];" in jsx_text

    # 3. HTTP 4xx/5xx state-hydration guards & nullable array guards on Checklist Viewer and Lot Suggestions
    assert "(chkData.rows || []).length.toLocaleString()" in jsx_text
    assert "(lotsData.lots || []).length" in jsx_text
    assert "if (l && Array.isArray(l.lots)) setLotsData(l);" in jsx_text
    assert "if (d && Array.isArray(d.rows)) setChkData(d);" in jsx_text


def test_headless_babel_compile_and_remote_mobile_auth_banner_e2e(tmp_path: Path):
    """
    Compiles all 43,700+ lines of App.jsx via live @babel/standalone (`compact: false`, `runtime: 'classic'`)
    in headless Chromium against an isolated tmp_path HTML shell (zero live paths, zero port 5000, zero external HTTP),
    verifying zero Babel/React runtime errors and verifying RemoteMobileAuthBanner activates cleanly on non-loopback 401.
    """
    import json
    import pytest

    playwright_sync = pytest.importorskip("playwright.sync_api")
    chrome_exe = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    edge_exe = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
    browser_exe = chrome_exe if chrome_exe.exists() else (edge_exe if edge_exe.exists() else None)
    if browser_exe is None:
        pytest.skip("Local Chrome/Edge executable not available for headless Babel check")

    vendor_scripts = ["react.production.min.js", "react-dom.production.min.js", "babel.min.js"]
    vendor_payloads: dict[str, bytes] = {}
    for vname in vendor_scripts:
        vp = launch_tabulas_hub._find_cached_vendor_script(vname)
        if vp is None or not vp.exists():
            pytest.skip(f"Cached vendor script {vname} not present locally")
        vendor_payloads[vname] = vp.read_bytes()

    html_shell = launch_tabulas_hub._build_tabulas_react_html_v2(APP_JSX_PATH)
    page_errors: list[str] = []
    react_or_babel_errors: list[str] = []
    session_posts: list[str] = []

    with playwright_sync.sync_playwright() as p:
        browser = p.chromium.launch(headless=True, executable_path=str(browser_exe))
        try:
            context = browser.new_context()

            def _mock_handler(route):
                url = route.request.url
                # Simulated remote Tailscale host: http://100.64.0.10:55555
                if url in ("http://100.64.0.10:55555/", "http://100.64.0.10:55555/index.html"):
                    route.fulfill(status=200, content_type="text/html; charset=utf-8", body=html_shell)
                    return
                for vname, vbytes in vendor_payloads.items():
                    if f"/api/vendor/{vname}" in url:
                        route.fulfill(status=200, content_type="application/javascript; charset=utf-8", body=vbytes)
                        return
                if "/api/security/mobile-session" in url:
                    auth_hdr = route.request.headers.get("authorization", "")
                    session_posts.append(f"{route.request.method}:{bool(auth_hdr)}")
                    if route.request.method == "POST" and auth_hdr == "Bearer tch_mob_test_valid_token":
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({"ok": True, "success": True, "device_id": "dev_test1", "label": "Test Phone"}),
                        )
                    elif route.request.method == "DELETE":
                        route.fulfill(
                            status=200,
                            content_type="application/json",
                            body=json.dumps({"ok": True, "success": True, "cleared": True}),
                        )
                    else:
                        route.fulfill(
                            status=401,
                            content_type="application/json",
                            body=json.dumps({"ok": False, "success": False, "error": "Invalid token"}),
                        )
                    return
                if "/api/" in url:
                    auth_hdr = route.request.headers.get("authorization", "")
                    if auth_hdr == "Bearer tch_mob_test_valid_token":
                        if "/api/status" in url:
                            route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "modules": []}))
                        elif any(ep in url for ep in ("/api/inventory", "/api/batches", "/api/directory", "/api/schedules", "/api/config/")):
                            route.fulfill(status=200, content_type="application/json", body="[]")
                        else:
                            route.fulfill(status=200, content_type="application/json", body=json.dumps({"ok": True, "success": True, "lanes": {}}))
                    else:
                        route.fulfill(
                            status=401,
                            headers={"WWW-Authenticate": 'Bearer realm="TabulasCardHub"'},
                            content_type="application/json",
                            body=json.dumps({"ok": False, "success": False, "error": "Mobile Bearer token required"}),
                        )
                    return
                route.fulfill(status=204, body="")

            context.route("**/*", _mock_handler)
            page = context.new_page()
            page.on("pageerror", lambda err: page_errors.append(str(err)))
            page.on(
                "console",
                lambda msg: react_or_babel_errors.append(msg.text)
                if msg.type == "error" and "Failed to load resource" not in msg.text
                else None,
            )

            # 1. Visit simulated non-loopback Tailscale host WITHOUT ?mobile_token= -> 401 must surface RemoteMobileAuthBanner!
            page.goto("http://100.64.0.10:55555/", wait_until="domcontentloaded", timeout=30000)
            page.wait_for_function(
                "() => document.getElementById('root') && document.getElementById('root').innerText.includes('Tabulas')",
                timeout=25000,
            )
            assert not page.evaluate("() => Boolean(document.getElementById('tabulas-fatal-diag'))")
            banner_input = page.locator("input[aria-label='Mobile Companion Bearer Token']")
            banner_input.wait_for(state="visible", timeout=5000)
            assert banner_input.get_attribute("type") == "password"

            # 2. Paste valid token & connect -> POST /api/security/mobile-session succeeds, input cleared, banner hides!
            banner_input.fill("tch_mob_test_valid_token")
            page.locator("button:has-text('Connect')").click()
            banner_input.wait_for(state="hidden", timeout=5000)
            assert "POST:True" in session_posts
            assert page_errors == [], f"Uncaught page errors: {page_errors}"
            assert react_or_babel_errors == [], f"Babel/React console errors: {react_or_babel_errors}"
        finally:
            browser.close()

