(() => {
  const PLACEHOLDER_SVG = 'data:image/svg+xml;utf8,' + encodeURIComponent(
    '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 240 180" fill="none">' +
    '<rect width="240" height="180" fill="#f1f5f9"/>' +
    '<rect x="78" y="42" width="84" height="96" rx="12" fill="#e2e8f0" stroke="#cbd5e1" stroke-width="2"/>' +
    '<circle cx="120" cy="122" r="5" fill="#94a3b8"/>' +
    '<rect x="92" y="58" width="56" height="52" rx="4" fill="#f8fafc"/>' +
    '<text x="120" y="160" font-family="Inter,sans-serif" font-size="11" fill="#64748b" text-anchor="middle">No image yet</text></svg>'
  );

  const state = {
    view: 'overview',
    data: null,
    filter: 'all',
    search: '',
    category: '',
    brand: '',
    sort: 'title_asc',
    layout: localStorage.getItem('wexpo_layout') || (window.innerWidth < 860 ? 'grid' : 'grid'),
    page: 1,
    pageSize: 24,
    trackedSearch: '',
    selectedKey: null,
    runsData: [],
    runsPollTimer: null,
    lastActiveCount: 0,
  };

  const $ = (id) => document.getElementById(id);
  const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({
    '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'
  }[c]));

  function toNum(v) {
    if (v === null || v === undefined || v === '') return null;
    const n = parseFloat(String(v).replace(/[₹,\s]/g, ''));
    return Number.isFinite(n) ? n : null;
  }

  function fmtRs(v) {
    const n = toNum(v);
    if (n === null) return 'N/A';
    return '₹' + n.toLocaleString('en-IN', { maximumFractionDigits: n % 1 === 0 ? 0 : 2 });
  }

  function largeImg(url) {
    if (!url) return PLACEHOLDER_SVG;
    return url.replace('/thumb/', '/large/');
  }

  function thumbImg(url) {
    return url || PLACEHOLDER_SVG;
  }

  function toast(msg, kind = '') {
    const el = document.createElement('div');
    el.className = 'toast ' + kind;
    el.textContent = msg;
    $('toastStack').appendChild(el);
    setTimeout(() => { el.remove(); }, 3800);
  }

  const tgApp = window.Telegram?.WebApp || null;
  const tgInitData = tgApp?.initData || '';
  if (tgApp && tgInitData) {
    try { tgApp.ready(); tgApp.expand(); } catch (_) {}
  }

  function initTheme() {
    const fallback = (tgApp && tgApp.colorScheme === 'dark') ? 'dark' : 'light';
    const saved = localStorage.getItem('wexpo_theme') || fallback;
    document.documentElement.setAttribute('data-theme', saved);
    $('btnTheme').addEventListener('click', () => {
      const next = document.documentElement.getAttribute('data-theme') === 'dark' ? 'light' : 'dark';
      document.documentElement.setAttribute('data-theme', next);
      localStorage.setItem('wexpo_theme', next);
    });
  }

  function isTargetSeller(seller) {
    const target = (state.data?.meta?.target_seller || 'WEXPO TECHNOLOGIES').toUpperCase();
    return Boolean(seller && seller.toUpperCase().includes(target));
  }

  function isUnknownSeller(seller) {
    return !seller || seller.toUpperCase().startsWith('UNKNOWN');
  }

  function isInStock(p) {
    const s = (p.stock_status || '').toLowerCase();
    const q = toNum(p.quantity);
    if (s.includes('out of stock') || s.includes('unavailable') || s.includes('sold out')) return false;
    if (q !== null && q <= 0) return false;
    return s.includes('in stock') || (q !== null && q > 0);
  }

  function buyboxStatus(p) {
    if (!p.tracked || isUnknownSeller(p.seller)) return 'unknown';
    return isTargetSeller(p.seller) ? 'won' : 'lost';
  }

  function productKey(p) {
    return p.key || `${p.sku || ''}|${p.url || ''}|${p.monitor_id || ''}`;
  }

  async function api(path, options = {}) {
    const authHeaders = tgInitData ? { 'X-Telegram-Init-Data': tgInitData } : {};
    const res = await fetch(path, {
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', ...authHeaders, ...(options.headers || {}) },
      ...options,
    });
    const json = await res.json().catch(() => ({ ok: false, error: `HTTP ${res.status}` }));
    if (!res.ok || json.ok === false) {
      const err = new Error(json.error || `Request failed (${res.status})`);
      err.status = res.status;
      throw err;
    }
    return json;
  }

  async function loadData(silent = false) {
    try {
      const data = await api('/api/state');
      state.data = data;
      state.runsData = data.runs || [];
      updateChrome();
      populateDropdowns();
      renderCurrentView();
      if (state.selectedKey) {
        const p = (state.data.products || []).find((x) => productKey(x) === state.selectedKey);
        if (p) renderDrawer(p);
      }
      scheduleRunsPoll();
    } catch (err) {
      if (!silent) toast('Load failed: ' + err.message, 'err');
      $('pageSubtitle').textContent = err.status === 401
        ? 'Unauthorized — open this dashboard using /web in your Telegram bot.'
        : ('Error loading data: ' + err.message);
    }
  }

  function isRunActive(r) {
    return ['queued', 'running', 'waiting', 'stopping'].includes(String(r?.status || '').toLowerCase());
  }

  async function pollRuns() {
    try {
      const res = await api('/api/runs');
      state.runsData = res.runs || [];
      const activeCount = Number(res.active_count || 0);
      if (state.data?.meta) {
        state.data.meta.active_runs_count = activeCount;
        state.data.meta.dry_run = res.dry_run;
        state.data.meta.telegram_configured = res.telegram_configured;
      }
      updateRunBadges(activeCount);
      if (state.view === 'runner') {
        renderRunnerRunsOnly();
      }
      if (state.selectedKey) {
        const p = (state.data?.products || []).find((x) => productKey(x) === state.selectedKey);
        if (p) updateDrawerRunBanner(p);
      }
      // Refresh full state once when an active run finishes so sellers/costs/logs update immediately.
      if (state.lastActiveCount > 0 && activeCount === 0) {
        state.lastActiveCount = 0;
        await loadData(true);
        return;
      }
      state.lastActiveCount = activeCount;
      scheduleRunsPoll();
    } catch (err) {
      if (err && err.status === 401) return;
      scheduleRunsPoll(5000);
    }
  }

  function scheduleRunsPoll(customMs = null) {
    if (state.runsPollTimer) clearTimeout(state.runsPollTimer);
    const activeCount = (state.runsData || []).filter(isRunActive).length;
    const ms = customMs !== null ? customMs : (activeCount > 0 ? 1500 : (state.view === 'runner' ? 6000 : 15000));
    state.runsPollTimer = setTimeout(pollRuns, ms);
  }

  function updateRunBadges(activeCount) {
    const badge = $('navActiveRuns');
    const chip = $('topRunningChip');
    if (badge) {
      badge.textContent = activeCount;
      badge.classList.toggle('live-pulse', activeCount > 0);
    }
    if (chip) {
      chip.classList.toggle('hidden', activeCount <= 0);
      if (activeCount > 0) chip.textContent = `● ${activeCount} Running`;
    }
  }

  function updateChrome() {
    const m = state.data.meta;
    const products = state.data.products || [];
    const trackedCount = (state.data.monitors || []).length;
    $('navCatalogCount').textContent = products.length;
    $('navTrackedCount').textContent = trackedCount;
    $('sidebarMeta').textContent = `Target: ${m.target_seller}`;

    const isDry = Boolean(m.dry_run);
    $('topModePill').textContent = isDry ? 'DRY RUN' : 'LIVE MODE';
    $('topModePill').className = 'pill-mode ' + (isDry ? 'dry' : 'live');
    $('sidebarModeCard').className = 'mode-card ' + (isDry ? '' : 'live');
    $('sidebarModeTitle').textContent = isDry ? 'DRY RUN MODE' : 'LIVE MODE ACTIVE';
    $('sidebarModeDesc').textContent = isDry ? 'Zero real EMIS price edits' : 'Updates post to EMIS!';

    const withImgs = products.filter((p) => p.image_url).length;
    const activeCount = (state.runsData || []).filter(isRunActive).length;
    state.lastActiveCount = activeCount;
    updateRunBadges(activeCount);
    $('pageSubtitle').textContent =
      `${products.length} listed • ${trackedCount} tracked • ${withImgs} images • DB synced ${m.db_mtime || 'now'}`;
  }

  function populateDropdowns() {
    const products = state.data.products || [];
    const cats = [...new Set(products.map((p) => p.category).filter(Boolean))].sort();
    const brands = [...new Set(products.map((p) => p.brand).filter(Boolean))].sort();

    const prevCat = $('filterCategory').value;
    $('filterCategory').innerHTML = '<option value="">All Categories</option>' +
      cats.map((c) => `<option value="${esc(c)}">${esc(c)}</option>`).join('');
    if (cats.includes(prevCat)) $('filterCategory').value = prevCat;

    const prevBrand = $('filterBrand').value;
    $('filterBrand').innerHTML = '<option value="">All Brands</option>' +
      brands.map((b) => `<option value="${esc(b)}">${esc(b)}</option>`).join('');
    if (brands.includes(prevBrand)) $('filterBrand').value = prevBrand;
  }

  function setView(viewName, presetFilter = null) {
    state.view = viewName;
    if (presetFilter) {
      state.filter = presetFilter;
      state.page = 1;
    }
    const titles = {
      overview: 'Overview',
      catalog: 'All Listed Products',
      tracked: 'Tracked & Price Rules',
      runner: 'Run & Live Progress',
      logs: 'Activity & Audit Logs',
      users: 'Users & Settings',
    };
    $('pageTitle').textContent = titles[viewName] || 'Dashboard';
    document.querySelectorAll('.view').forEach((v) => v.classList.toggle('active', v.id === `view-${viewName}`));
    document.querySelectorAll('.nav-item, .bnav-item').forEach((b) => b.classList.toggle('active', b.dataset.view === viewName));
    renderCurrentView();
    if (viewName === 'runner') pollRuns();
    window.scrollTo({ top: 0, behavior: 'smooth' });
  }

  function renderCurrentView() {
    if (!state.data) return;
    if (state.view === 'overview') renderOverview();
    if (state.view === 'catalog') renderCatalog();
    if (state.view === 'tracked') renderTracked();
    if (state.view === 'runner') renderRunner();
    if (state.view === 'logs') renderLogs();
    if (state.view === 'users') renderUsers();
  }

  function getCounts() {
    const products = state.data.products || [];
    const c = { all: products.length, instock: 0, oos: 0, tracked: 0, lost: 0, won: 0, ruled: 0, unknown: 0 };
    for (const p of products) {
      if (isInStock(p)) c.instock++; else c.oos++;
      if (p.tracked) {
        c.tracked++;
        const bb = buyboxStatus(p);
        if (bb === 'won') c.won++;
        else if (bb === 'lost') c.lost++;
        else c.unknown++;
      }
      if (p.min_cost_price) c.ruled++;
    }
    return c;
  }

  function renderOverview() {
    const c = getCounts();
    const products = state.data.products || [];
    const withImgs = products.filter((p) => p.image_url).length;
    const lostInStock = products.filter((p) => buyboxStatus(p) === 'lost' && isInStock(p));

    $('kpiGrid').innerHTML = [
      { label: 'Total Listed Products', val: c.all, sub: `${withImgs} with product images`, cls: '', go: ['catalog', 'all'] },
      { label: 'In Stock on EMIS', val: c.instock, sub: `${c.oos} Out Of Stock`, cls: 'green', go: ['catalog', 'instock'] },
      { label: 'Buy Box Winning', val: c.won, sub: `of ${c.tracked} tracked monitors`, cls: 'green', go: ['catalog', 'won'] },
      { label: 'Buy Box Lost', val: c.lost, sub: `${lostInStock.length} in stock & actionable`, cls: 'red', go: ['catalog', 'lost'] },
    ].map((k) => `
      <div class="kpi-card ${k.cls}" data-goto="${k.go[0]}" data-filter="${k.go[1]}">
        <div class="kpi-label">${esc(k.label)}</div>
        <div class="kpi-value">${k.val}</div>
        <div class="kpi-sub">${esc(k.sub)}</div>
      </div>
    `).join('');

    const pct = (n, d) => (d > 0 ? Math.round((n / d) * 100) : 0);
    const barRow = (label, n, d, cls) => `
      <div>
        <div class="bar-row-top"><span><strong>${esc(label)}</strong></span><span class="mono">${n} / ${d} (${pct(n, d)}%)</span></div>
        <div class="bar-track"><div class="bar-fill ${cls}" style="width:${pct(n, d)}%"></div></div>
      </div>
    `;
    $('healthBars').innerHTML =
      barRow('In Stock Catalog', c.instock, c.all, 'green') +
      barRow('Winning Tracked Buy Box', c.won, Math.max(1, c.won + c.lost), 'teal') +
      barRow('Lost Tracked Buy Box', c.lost, Math.max(1, c.won + c.lost), 'red') +
      barRow('Product Images Cached', withImgs, c.all, 'amber') +
      barRow('Monitors with Min Cost Rule', c.ruled, Math.max(1, c.tracked), 'teal');
    $('healthUpdated').textContent = `EMIS synced: ${state.data.meta.catalog_mtime || '—'}`;

    if (lostInStock.length === 0) {
      $('lostActionList').innerHTML = '<div class="empty-state">No in-stock products currently losing Buy Box.</div>';
    } else {
      $('lostActionList').innerHTML = lostInStock.slice(0, 7).map((p) => `
        <div class="compact-item" data-open-key="${esc(productKey(p))}">
          <img class="compact-thumb" src="${esc(thumbImg(p.image_url))}" alt="" loading="lazy" onerror="this.src='${PLACEHOLDER_SVG}'">
          <div class="compact-info">
            <div class="compact-title">${esc(p.title || p.sku)}</div>
            <div class="compact-sub">Lost to <strong>${esc(p.seller)}</strong> • Cost ${esc(fmtRs(p.cost_price))} • Qty ${esc(p.quantity ?? '—')}</div>
          </div>
          <span class="badge badge-red">Lost</span>
        </div>
      `).join('');
    }

    const catMap = {};
    for (const p of products) {
      const cat = p.category || 'Uncategorized';
      catMap[cat] = (catMap[cat] || 0) + 1;
    }
    const sortedCats = Object.entries(catMap).sort((a, b) => b[1] - a[1]);
    $('categoryBreakdown').innerHTML = sortedCats.map(([cat, count]) => `
      <div class="chip-stat" data-cat-jump="${esc(cat)}">
        <span>${esc(cat)}</span><strong>${count}</strong>
      </div>
    `).join('');

    const logs = (state.data.reprice_logs || []).slice(0, 4);
    const hist = (state.data.seller_history || []).slice(0, 4);
    const actHtml = [];
    for (const l of logs) {
      actHtml.push(`
        <div class="compact-item">
          <span class="badge ${l.dry_run ? 'badge-amber' : 'badge-teal'}">${esc(l.status)}</span>
          <div class="compact-info">
            <div class="compact-title mono">${esc(l.sku)}</div>
            <div class="compact-sub">${esc(l.created_at)} • ${esc(l.note || '')}</div>
          </div>
        </div>
      `);
    }
    for (const h of hist) {
      actHtml.push(`
        <div class="compact-item">
          <span class="badge badge-slate">BB</span>
          <div class="compact-info">
            <div class="compact-title">${esc(h.title || h.sku || ('#' + h.monitor_id))}</div>
            <div class="compact-sub">${esc(h.old_seller)} → <strong>${esc(h.new_seller)}</strong> (${esc(h.changed_at)})</div>
          </div>
        </div>
      `);
    }
    $('overviewActivity').innerHTML = actHtml.length ? actHtml.join('') : '<div class="empty-state">No price or seller changes logged yet.</div>';
  }

  function filteredProducts() {
    const q = state.search.trim().toLowerCase();
    const list = (state.data.products || []).filter((p) => {
      if (state.filter === 'instock' && !isInStock(p)) return false;
      if (state.filter === 'oos' && isInStock(p)) return false;
      if (state.filter === 'tracked' && !p.tracked) return false;
      if (state.filter === 'lost' && buyboxStatus(p) !== 'lost') return false;
      if (state.filter === 'won' && buyboxStatus(p) !== 'won') return false;
      if (state.filter === 'ruled' && !p.min_cost_price) return false;
      if (state.category && (p.category || '') !== state.category) return false;
      if (state.brand && (p.brand || '') !== state.brand) return false;
      if (q) {
        const hay = [p.title, p.sku, p.brand, p.category, p.seller, p.hsn_code, p.url].join(' ').toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });

    const numOrNeg = (v) => { const n = toNum(v); return n === null ? -1 : n; };
    const spread = (p) => {
      const s = toNum(p.selling_price), c = toNum(p.cost_price);
      return s !== null && c !== null ? s - c : -999999;
    };
    list.sort((a, b) => {
      switch (state.sort) {
        case 'cost_desc': return numOrNeg(b.cost_price) - numOrNeg(a.cost_price);
        case 'cost_asc': return (toNum(a.cost_price) ?? 9e9) - (toNum(b.cost_price) ?? 9e9);
        case 'selling_desc': return numOrNeg(b.selling_price) - numOrNeg(a.selling_price);
        case 'spread_desc': return spread(b) - spread(a);
        case 'qty_desc': return numOrNeg(b.quantity) - numOrNeg(a.quantity);
        default: return (a.title || a.sku || '').localeCompare(b.title || b.sku || '');
      }
    });
    return list;
  }

  function renderCatalog() {
    const counts = getCounts();
    document.querySelectorAll('[data-cnt]').forEach((el) => {
      const k = el.dataset.cnt;
      el.textContent = counts[k] ?? 0;
    });
    document.querySelectorAll('#catalogPills .pill').forEach((p) => {
      p.classList.toggle('active', p.dataset.filter === state.filter);
    });
    $('btnLayoutGrid').classList.toggle('active', state.layout === 'grid');
    $('btnLayoutTable').classList.toggle('active', state.layout === 'table');

    const items = filteredProducts();
    const totalPages = Math.max(1, Math.ceil(items.length / state.pageSize));
    state.page = Math.max(1, Math.min(state.page, totalPages));
    const start = (state.page - 1) * state.pageSize;
    const slice = items.slice(start, start + state.pageSize);

    $('catalogResultCount').textContent = `Showing ${slice.length} of ${items.length} products (Page ${state.page}/${totalPages})`;

    if (state.layout === 'grid') {
      $('catalogGrid').classList.remove('hidden');
      $('catalogTableWrap').classList.add('hidden');
      $('catalogGrid').innerHTML = slice.length ? slice.map((p) => {
        const stockOk = isInStock(p);
        const bb = buyboxStatus(p);
        const bbBadge = bb === 'won'
          ? '<span class="badge badge-green">Winning</span>'
          : bb === 'lost'
            ? '<span class="badge badge-red">Lost BB</span>'
            : p.tracked
              ? '<span class="badge badge-amber">Unchecked</span>'
              : '';
        return `
          <article class="product-card" data-open-key="${esc(productKey(p))}">
            <div class="card-img-wrap">
              <div class="card-badges">
                <span class="badge ${stockOk ? 'badge-green' : 'badge-red'}">${stockOk ? `In Stock (${esc(p.quantity ?? '?')})` : 'Out Of Stock'}</span>
                ${bbBadge}
              </div>
              <img src="${esc(thumbImg(p.image_url))}" alt="${esc(p.title || p.sku)}" loading="lazy" onerror="this.src='${PLACEHOLDER_SVG}'">
            </div>
            <div class="card-body">
              <div class="card-brand">${esc(p.brand || p.category || 'EMIS')}</div>
              <div class="card-title">${esc(p.title || p.sku || 'Untitled')}</div>
              <div class="card-sku" title="${esc(p.sku)}">SKU: ${esc(p.sku || '—')}</div>
              <div class="card-prices">
                <div><div class="price-mini-label">Cost</div><div class="price-mini-val">${esc(fmtRs(p.cost_price))}</div></div>
                <div><div class="price-mini-label">Selling</div><div class="price-mini-val">${esc(fmtRs(p.selling_price))}</div></div>
                <div><div class="price-mini-label">Min Floor</div><div class="price-mini-val">${p.min_cost_price ? esc(fmtRs(p.min_cost_price)) : '—'}</div></div>
              </div>
              <div class="card-footer">
                <span class="card-seller">${p.tracked && p.seller ? 'BB: ' + esc(p.seller) : esc(p.category || 'Not tracked')}</span>
                <span class="badge badge-teal">Details</span>
              </div>
            </div>
          </article>
        `;
      }).join('') : '<div class="empty-state">No products match your filters.</div>';
    } else {
      $('catalogGrid').classList.add('hidden');
      $('catalogTableWrap').classList.remove('hidden');
      $('catalogTableBody').innerHTML = slice.length ? slice.map((p) => {
        const stockOk = isInStock(p);
        const bb = buyboxStatus(p);
        const bbHtml = bb === 'won'
          ? `<span class="badge badge-green">${esc(p.seller)}</span>`
          : bb === 'lost'
            ? `<span class="badge badge-red">${esc(p.seller)}</span>`
            : `<span class="muted">${p.tracked ? esc(p.seller || 'UNKNOWN') : 'Not tracked'}</span>`;
        return `
          <tr data-open-key="${esc(productKey(p))}" style="cursor:pointer">
            <td>
              <div class="tbl-prod">
                <img class="tbl-thumb" src="${esc(thumbImg(p.image_url))}" alt="" loading="lazy" onerror="this.src='${PLACEHOLDER_SVG}'">
                <div>
                  <div class="tbl-title">${esc(p.title || p.sku)}</div>
                  <div class="tbl-sku" title="${esc(p.sku)}">${esc(p.sku || '—')}</div>
                </div>
              </div>
            </td>
            <td><span class="badge ${stockOk ? 'badge-green' : 'badge-red'}">${stockOk ? `In Stock (${esc(p.quantity ?? '?')})` : 'OOS (0)'}</span></td>
            <td>${bbHtml}</td>
            <td class="num">${esc(fmtRs(p.mrp))}</td>
            <td class="num">${esc(fmtRs(p.selling_price))}</td>
            <td class="num"><strong>${esc(fmtRs(p.cost_price))}</strong></td>
            <td class="num">${p.min_cost_price ? esc(fmtRs(p.min_cost_price)) : '—'}</td>
            <td class="num">${esc(p.buybox_cost || 'NA')}</td>
            <td><button class="btn btn-secondary btn-xs" type="button" data-open-key="${esc(productKey(p))}">Manage</button></td>
          </tr>
        `;
      }).join('') : '<tr><td colspan="9" class="empty-state">No products match your filters.</td></tr>';
    }

    $('catalogPagination').innerHTML = totalPages <= 1 ? '' : `
      <button class="btn btn-secondary btn-sm" id="pgPrev" type="button" ${state.page <= 1 ? 'disabled' : ''}>← Prev</button>
      <span class="page-info">Page ${state.page} of ${totalPages}</span>
      <button class="btn btn-secondary btn-sm" id="pgNext" type="button" ${state.page >= totalPages ? 'disabled' : ''}>Next →</button>
    `;
    if ($('pgPrev')) $('pgPrev').onclick = () => { state.page--; renderCatalog(); window.scrollTo({ top: 0, behavior: 'smooth' }); };
    if ($('pgNext')) $('pgNext').onclick = () => { state.page++; renderCatalog(); window.scrollTo({ top: 0, behavior: 'smooth' }); };
  }

  function renderTracked() {
    const q = state.trackedSearch.trim().toLowerCase();
    const monitors = (state.data.monitors || []).filter((m) => {
      if (!q) return true;
      return [m.sku, m.title, m.url, m.seller, m.chat_id].join(' ').toLowerCase().includes(q);
    });
    $('trackedTableBody').innerHTML = monitors.length ? monitors.map((m) => {
      const invalidUrl = !String(m.url || '').includes('snapmint.com/p/');
      const bbCls = isUnknownSeller(m.seller) ? 'badge-amber' : isTargetSeller(m.seller) ? 'badge-green' : 'badge-red';
      const matchingProd = (state.data.products || []).find((p) => p.monitor_id === m.id);
      const stockTxt = matchingProd ? `${matchingProd.stock_status} (${matchingProd.quantity ?? '?'})` : (m.last_emis_stock || '—');
      return `
        <tr>
          <td class="mono">#${m.id}<div class="muted">${esc(m.chat_id)}</div></td>
          <td>
            <div class="tbl-title">${esc(m.title || '—')} ${invalidUrl ? '<span class="badge badge-red">Bad URL</span>' : ''}</div>
            <div class="tbl-sku" title="${esc(m.sku)}">${esc(m.sku || 'MISSING SKU')}</div>
          </td>
          <td><span class="badge ${bbCls}">${esc(m.seller || 'UNKNOWN')}</span></td>
          <td>${esc(stockTxt)}</td>
          <td class="num">${esc(fmtRs(matchingProd?.cost_price ?? m.last_emis_cost))}</td>
          <td class="num">${m.min_cost_price ? esc(fmtRs(m.min_cost_price)) : '—'}</td>
          <td class="num">${m.price_step ? esc(fmtRs(m.price_step)) : '₹100'}</td>
          <td><span class="badge ${m.auto_reprice && m.min_cost_price ? 'badge-teal' : 'badge-slate'}">${m.auto_reprice && m.min_cost_price ? 'ON' : 'OFF'}</span></td>
          <td>
            <div style="display:flex;gap:5px">
              ${matchingProd ? `<button class="btn btn-secondary btn-xs" type="button" data-open-key="${esc(productKey(matchingProd))}">Edit</button>` : ''}
              <button class="btn btn-danger btn-xs" type="button" data-del-mon="${m.id}" data-del-chat="${m.chat_id}">Remove</button>
            </div>
          </td>
        </tr>
      `;
    }).join('') : '<tr><td colspan="9" class="empty-state">No tracked monitors.</td></tr>';
  }

  function runStatusBadge(status) {
    const s = String(status || '').toLowerCase();
    if (s === 'won' || s === 'completed') return `<span class="badge badge-green">${esc(s.toUpperCase())}</span>`;
    if (s === 'running' || s === 'queued') return `<span class="badge badge-teal">${esc(s.toUpperCase())}</span>`;
    if (s === 'waiting' || s === 'stopping' || s === 'min_reached' || s === 'skipped_oos' || s === 'max_steps') return `<span class="badge badge-amber">${esc(s.toUpperCase())}</span>`;
    if (s === 'stopped') return `<span class="badge badge-slate">STOPPED</span>`;
    return `<span class="badge badge-red">${esc(s.toUpperCase() || 'ERR')}</span>`;
  }

  function renderRunner() {
    const m = state.data.meta;
    const isDry = Boolean(m.dry_run);
    $('runnerModeBadge').textContent = isDry ? 'DRY RUN' : 'LIVE MODE';
    $('runnerModeBadge').className = 'pill-mode ' + (isDry ? 'dry' : 'live');
    $('repriceMaxSteps').max = String(m.max_reprice_steps || 20);
    if (!$('repriceMaxSteps').dataset.touched) $('repriceMaxSteps').value = String(m.max_reprice_steps || 20);
    if (!$('repriceWaitSec').dataset.touched) $('repriceWaitSec').value = String(m.reprice_wait_seconds || 60);

    $('runnerSafetyNote').innerHTML = isDry
      ? '<strong>DRY RUN is active in .env:</strong> Running any mode previews live EMIS cost &amp; next step safely with <strong>zero real price edits</strong>. Set <code>AUTO_REPRICE_DRY_RUN=false</code> in <code>.env</code> when ready for live updates.'
      : '<strong>LIVE MODE is active in .env:</strong> <code>Lower Once</code> / <code>Auto Loop</code> will POST real Cost Price updates to EMIS (blocked if Out Of Stock, Winning Buy Box, or below Min Floor). <code>Dry-Run Preview</code> always stays read-only.';

    const ruledMons = (state.data.monitors || []).filter((mon) => toNum(mon.min_cost_price) > 0);
    const sel = $('repriceTarget');
    const prevVal = sel.value;
    const opts = [
      `<option value="all_eligible">All Eligible Lost (Ruled &amp; Rule ON)</option>`,
      `<option value="all_ruled">All Ruled Products (${ruledMons.length})</option>`,
    ];
    for (const mon of ruledMons) {
      const bb = isUnknownSeller(mon.seller) ? 'UNK' : isTargetSeller(mon.seller) ? 'WIN' : 'LOST';
      opts.push(`<option value="mon:${mon.id}">#${mon.id} ${esc(mon.sku || mon.title)} [${bb} • Min ${esc(fmtRs(mon.min_cost_price))}]</option>`);
    }
    sel.innerHTML = opts.join('');
    if ([...sel.options].some((o) => o.value === prevVal)) sel.value = prevVal;
    else if (ruledMons.length > 0) sel.value = `mon:${ruledMons[0].id}`;

    $('btnSendBotPrompt').disabled = !m.telegram_configured;

    $('ruledQuickBody').innerHTML = ruledMons.length ? ruledMons.map((mon) => {
      const prod = (state.data.products || []).find((p) => p.monitor_id === mon.id);
      const liveCost = prod?.cost_price ?? mon.last_emis_cost;
      const stockTxt = prod ? `${prod.stock_status} (${prod.quantity ?? '?'})` : (mon.last_emis_stock || '—');
      const bbCls = isUnknownSeller(mon.seller) ? 'badge-amber' : isTargetSeller(mon.seller) ? 'badge-green' : 'badge-red';
      const stepAmt = mon.price_step || m.default_step || 100;
      return `
        <tr>
          <td>
            <div class="tbl-title">#${mon.id} ${esc(mon.title || mon.sku)}</div>
            <div class="tbl-sku">${esc(mon.sku || 'MISSING SKU')}</div>
          </td>
          <td><span class="badge ${bbCls}">${esc(mon.seller || 'UNKNOWN')}</span></td>
          <td>${esc(stockTxt)}</td>
          <td class="num"><strong>${esc(fmtRs(liveCost))}</strong></td>
          <td class="num">${esc(fmtRs(mon.min_cost_price))}</td>
          <td class="num">-${esc(fmtRs(stepAmt))}</td>
          <td>
            <div style="display:flex;gap:5px;flex-wrap:wrap">
              <button class="btn btn-secondary btn-xs" type="button" data-quick-check-id="${mon.id}">Check</button>
              <button class="btn btn-warn btn-xs" type="button" data-quick-reprice="${mon.id}" data-quick-mode="dry">Dry-Run</button>
              <button class="btn btn-primary btn-xs" type="button" data-quick-reprice="${mon.id}" data-quick-mode="once">${isDry ? 'Test 1 Step' : 'Lower 1x'}</button>
              <button class="btn btn-secondary btn-xs" type="button" data-send-prompt="${mon.id}">Send Bot</button>
            </div>
          </td>
        </tr>
      `;
    }).join('') : '<tr><td colspan="7" class="empty-state">No products have a Minimum Cost Price rule yet. Open any product to set one!</td></tr>';

    renderRunnerRunsOnly();
  }

  function renderRunnerRunsOnly() {
    const runs = state.runsData || [];
    const active = runs.filter(isRunActive);
    const done = runs.filter((r) => !isRunActive(r)).slice(0, 25);
    const nowTxt = new Date().toLocaleTimeString('en-IN', { hour12: true });
    if ($('runnerLastPoll')) $('runnerLastPoll').textContent = `Updated ${nowTxt}`;
    if ($('recentRunsCount')) $('recentRunsCount').textContent = done.length;

    if ($('activeRunsList')) {
      $('activeRunsList').innerHTML = active.length ? active.map((r) => {
        const total = Number(r.progress_total || r.max_steps || 0);
        const progressVal = r.status === 'waiting' || r.status === 'completed'
          ? Number(r.progress_done || r.current_step || 0)
          : Math.max(Number(r.progress_done || 0), Number(r.current_step || 0));
        const pct = total > 0 ? Math.min(100, Math.round((progressVal / total) * 100)) : 8;
        const srcBadge = String(r.source || '').toLowerCase() === 'web'
          ? '<span class="badge badge-teal">WEB</span>'
          : '<span class="badge badge-slate">BOT</span>';
        const modeBadge = r.dry_run
          ? '<span class="badge badge-amber">DRY RUN</span>'
          : '<span class="badge badge-red">LIVE</span>';
        const waitTxt = Number(r.wait_remaining_s || 0) > 0 ? `<span class="badge badge-amber">⏳ Wait ${r.wait_remaining_s}s</span>` : '';
        const fillCls = r.status === 'waiting' ? 'waiting' : (r.status === 'stopping' ? 'stopped' : '');
        const metrics = r.kind === 'check'
          ? `<div class="run-metric"><span>Checked</span><strong>${Number(r.checked || r.progress_done || 0)}/${total}</strong></div>
             <div class="run-metric"><span>Changed</span><strong>${Number(r.changed || 0)}</strong></div>
             <div class="run-metric"><span>Errors</span><strong>${Number(r.errors || 0)}</strong></div>
             ${r.current_item ? `<div class="run-metric"><span>Current</span><strong class="mono">${esc(r.current_item)}</strong></div>` : ''}`
          : `<div class="run-metric"><span>Step</span><strong>${Number(r.current_step || 0)}/${Number(r.max_steps || total)}</strong></div>
             <div class="run-metric"><span>Cost</span><strong class="mono">${esc(fmtRs(r.current_cost))}</strong></div>
             ${r.target_cost ? `<div class="run-metric"><span>Next</span><strong class="mono">${esc(fmtRs(r.target_cost))}</strong></div>` : ''}
             <div class="run-metric"><span>Min Floor</span><strong class="mono">${esc(fmtRs(r.min_cost))}</strong></div>
             ${r.seller ? `<div class="run-metric"><span>Buy Box</span><strong>${esc(r.seller)}</strong></div>` : ''}`;
        const logsHtml = Array.isArray(r.logs) && r.logs.length
          ? `<div class="run-log-box">${r.logs.map((ln) => esc(ln)).join('\n')}</div>`
          : '';
        return `
          <div class="run-card active">
            <div class="run-card-head">
              <div>
                <div class="run-card-title">
                  Run #${r.id} — ${esc(r.sku || r.title || r.kind)}
                </div>
                <div class="run-card-badges" style="margin-top:5px">
                  ${srcBadge} ${modeBadge} ${runStatusBadge(r.status)} ${waitTxt}
                  <span class="muted">${esc(String(r.kind || '').toUpperCase())} • ${esc(r.mode || '')}</span>
                </div>
              </div>
              <button class="btn btn-danger btn-xs" type="button" data-stop-run="${r.id}">⏹ Stop Run</button>
            </div>
            <div class="run-progress-wrap">
              <div class="run-progress-meta">
                <span>${esc(r.last_message || 'Working…')}</span>
                <strong class="mono">${pct}%</strong>
              </div>
              <div class="run-progress-track"><div class="run-progress-fill ${fillCls}" style="width:${pct}%"></div></div>
            </div>
            <div class="run-metrics">${metrics}</div>
            ${logsHtml}
          </div>
        `;
      }).join('') : '<div class="empty-state">No active runs right now. Start a manual check or reprice run above — bot runs also appear here automatically.</div>';
    }

    if ($('recentRunsBody')) {
      $('recentRunsBody').innerHTML = done.length ? done.map((r) => {
        const src = String(r.source || '').toLowerCase() === 'web' ? 'WEB' : 'BOT';
        const total = Number(r.progress_total || r.max_steps || 0);
        const doneN = Number(r.progress_done || r.current_step || 0);
        const costTxt = r.kind === 'check'
          ? '—'
          : (r.start_cost || r.current_cost ? `${fmtRs(r.start_cost ?? r.current_cost)}${r.target_cost ? ' → ' + fmtRs(r.target_cost) : ''}` : '—');
        return `
          <tr>
            <td class="mono">#${r.id}</td>
            <td><span class="badge ${src === 'WEB' ? 'badge-teal' : 'badge-slate'}">${src}</span></td>
            <td>${r.dry_run ? '<span class="badge badge-amber">DRY</span>' : '<span class="badge badge-red">LIVE</span>'}</td>
            <td>
              <div class="tbl-title">${esc(r.sku || r.title || r.kind)}</div>
              <div class="muted" style="font-size:0.72rem">${esc(r.kind)} • ${esc(r.mode)}</div>
            </td>
            <td>${runStatusBadge(r.status)}</td>
            <td class="mono">${doneN}/${total}</td>
            <td class="num">${esc(costTxt)}</td>
            <td class="muted">${esc(r.last_message || '')}</td>
            <td class="muted">${esc(r.finished_at || r.updated_at || '')}</td>
          </tr>
        `;
      }).join('') : '<tr><td colspan="9" class="empty-state">No runs recorded yet.</td></tr>';
    }
  }

  function updateDrawerRunBanner(p) {
    const el = $('drawerRunBanner');
    if (!el || !p.monitor_id) return;
    const active = (state.runsData || []).find((r) => isRunActive(r) && Number(r.monitor_id) === Number(p.monitor_id));
    if (!active) { el.classList.add('hidden'); return; }
    el.classList.remove('hidden');
    const total = Number(active.progress_total || active.max_steps || 1);
    const cur = Number(active.current_step || active.progress_done || 0);
    const pct = Math.min(100, Math.round((cur / Math.max(1, total)) * 100));
    el.innerHTML = `
      <div style="display:flex;justify-content:space-between;align-items:center;gap:8px">
        <strong>● Run #${active.id} (${esc(String(active.source).toUpperCase())}) — ${esc(active.status.toUpperCase())} ${cur}/${total} (${pct}%)</strong>
        <button class="btn btn-danger btn-xs" type="button" data-stop-run="${active.id}">Stop</button>
      </div>
      <div class="run-progress-track"><div class="run-progress-fill" style="width:${pct}%"></div></div>
      <div class="mono" style="font-size:0.74rem">${esc(active.last_message || '')}</div>
    `;
  }

  function renderLogs() {
    const rLogs = state.data.reprice_logs || [];
    $('repriceLogsCount').textContent = rLogs.length;
    $('repriceLogsBody').innerHTML = rLogs.length ? rLogs.map((l) => `
      <tr>
        <td class="muted">${esc(l.created_at)}</td>
        <td class="mono">${esc(l.sku)}</td>
        <td><span class="badge ${l.status === 'WON' || l.status === 'UPDATED' ? 'badge-green' : l.status === 'FAILED' || l.status === 'ERROR' ? 'badge-red' : 'badge-amber'}">${esc(l.status)}</span></td>
        <td>${l.dry_run ? '<span class="badge badge-amber">DRY</span>' : '<span class="badge badge-red">LIVE</span>'}</td>
        <td class="num">${l.old_cost_price ? esc(fmtRs(l.old_cost_price)) : '—'} → ${l.new_cost_price ? esc(fmtRs(l.new_cost_price)) : '—'}</td>
        <td class="muted">${esc(l.note || '')}</td>
      </tr>
    `).join('') : '<tr><td colspan="6" class="empty-state">No reprice logs yet.</td></tr>';

    const hist = state.data.seller_history || [];
    $('sellerHistCount').textContent = hist.length;
    $('sellerHistBody').innerHTML = hist.length ? hist.map((h) => `
      <tr>
        <td class="muted">${esc(h.changed_at)}</td>
        <td>${esc(h.title || h.sku || ('#' + h.monitor_id))}</td>
        <td>${esc(h.old_seller)} → <strong>${esc(h.new_seller)}</strong></td>
        <td class="num">${esc(h.price || '—')}</td>
      </tr>
    `).join('') : '<tr><td colspan="4" class="empty-state">No seller changes recorded yet.</td></tr>';

    const apps = state.data.reprice_approvals || [];
    $('approvalsCount').textContent = apps.length;
    $('approvalsBody').innerHTML = apps.length ? apps.map((a) => `
      <tr>
        <td class="mono">#${a.id}</td>
        <td class="mono">${esc(a.sku)}</td>
        <td>${esc(a.seller_at_prompt)}</td>
        <td class="num">${esc(fmtRs(a.start_cost_price))}</td>
        <td class="num">${esc(fmtRs(a.min_cost_price))}</td>
        <td class="num">${esc(fmtRs(a.step_amount))}</td>
        <td><span class="badge badge-slate">${esc(a.status)}</span></td>
        <td class="muted">${esc(a.created_at)}</td>
      </tr>
    `).join('') : '<tr><td colspan="8" class="empty-state">No approval requests yet.</td></tr>';
  }

  function renderUsers() {
    const m = state.data.meta;
    const admins = m.admin_chat_ids || [];
    const users = state.data.authorized_users || [];

    const html = [];
    for (const id of admins) {
      html.push(`
        <div class="compact-item" style="cursor:default">
          <span class="badge badge-teal">ADMIN</span>
          <div class="compact-info">
            <div class="compact-title mono">${esc(id)}</div>
            <div class="compact-sub">Configured in .env (cannot be revoked)</div>
          </div>
        </div>
      `);
    }
    for (const u of users) {
      html.push(`
        <div class="compact-item" style="cursor:default">
          <span class="badge badge-green">ALLOWED</span>
          <div class="compact-info">
            <div class="compact-title mono">${esc(u.chat_id)} ${u.label ? '— ' + esc(u.label) : ''}</div>
            <div class="compact-sub">Added ${esc(u.added_at)}</div>
          </div>
          <button class="btn btn-danger btn-xs" type="button" data-revoke-user="${esc(u.chat_id)}">Revoke</button>
        </div>
      `);
    }
    $('usersList').innerHTML = html.join('');

    const cfg = [
      ['Target Seller', m.target_seller],
      ['Repricer Mode', m.dry_run ? 'DRY RUN (Safe)' : 'LIVE (Real EMIS POST)'],
      ['EMIS Base URL', m.emis_base_url],
      ['EMIS Configured', m.emis_configured ? 'Yes' : 'No'],
      ['Default Step', fmtRs(m.default_step)],
      ['Wait Between Steps', `${m.reprice_wait_seconds}s`],
      ['Max Steps / Run', m.max_reprice_steps],
      ['Bot Check Interval', `${Math.round((m.check_interval_seconds || 3600) / 60)} min`],
      ['Database Source', m.db_path],
      ['Catalog Cache', m.catalog_mtime || '—'],
    ];
    $('settingsGrid').innerHTML = cfg.map(([k, v]) => `
      <div class="kv-box"><div class="kv-label">${esc(k)}</div><div class="kv-val">${esc(v)}</div></div>
    `).join('');
  }

  function openProduct(key) {
    const p = (state.data?.products || []).find((x) => productKey(x) === key);
    if (!p) return;
    state.selectedKey = key;
    renderDrawer(p);
    $('drawerBackdrop').classList.remove('hidden');
  }

  function closeDrawer() {
    state.selectedKey = null;
    $('drawerBackdrop').classList.add('hidden');
  }

  function renderDrawer(p) {
    $('drawerEyebrow').textContent = `${p.category || 'PRODUCT'} • ${p.brand || 'SNAPMINT'}`.toUpperCase();
    $('drawerTitle').textContent = p.title || p.sku || 'Product Details';

    const stockOk = isInStock(p);
    const bb = buyboxStatus(p);
    const cost = toNum(p.cost_price);
    const selling = toNum(p.selling_price);
    const spread = cost !== null && selling !== null ? selling - cost : null;
    const spreadPct = spread !== null && selling > 0 ? ((spread / selling) * 100).toFixed(1) + '%' : '—';
    const minCost = toNum(p.min_cost_price);
    const step = toNum(p.price_step) || toNum(state.data.meta.default_step) || 100;
    const canLower = stockOk && cost !== null && minCost !== null && cost > minCost;
    const nextCost = canLower ? Math.max(minCost, cost - step) : null;
    const isDry = Boolean(state.data.meta.dry_run);

    $('drawerBody').innerHTML = `
      <div class="detail-hero">
        <img src="${esc(largeImg(p.image_url))}" alt="${esc(p.title)}" onerror="this.src='${esc(thumbImg(p.image_url))}'">
      </div>

      <div class="detail-badges">
        <span class="badge ${stockOk ? 'badge-green' : 'badge-red'}">${stockOk ? `In Stock • Qty ${esc(p.quantity ?? '?')}` : `Out Of Stock • Qty ${esc(p.quantity ?? 0)}`}</span>
        ${bb === 'won' ? `<span class="badge badge-green">Buy Box: ${esc(p.seller)}</span>` : bb === 'lost' ? `<span class="badge badge-red">Lost to: ${esc(p.seller)}</span>` : `<span class="badge badge-slate">${p.tracked ? 'Seller: ' + esc(p.seller || 'UNKNOWN') : 'Not Tracked'}</span>`}
        ${p.min_cost_price ? `<span class="badge badge-teal">Floor: ${esc(fmtRs(p.min_cost_price))}</span>` : ''}
      </div>

      <div class="sku-copy-row">
        <div>
          <div class="kv-label">EMIS SKU</div>
          <code>${esc(p.sku || 'Missing SKU')}</code>
        </div>
        ${p.sku ? `<button class="btn btn-secondary btn-xs" type="button" id="btnCopySku">Copy</button>` : ''}
      </div>

      <div class="detail-grid">
        <div class="kv-box"><div class="kv-label">Your Cost Price</div><div class="kv-val">${esc(fmtRs(p.cost_price))}</div></div>
        <div class="kv-box"><div class="kv-label">Selling Price</div><div class="kv-val">${esc(fmtRs(p.selling_price))}</div></div>
        <div class="kv-box"><div class="kv-label">MRP</div><div class="kv-val">${esc(fmtRs(p.mrp))}</div></div>
        <div class="kv-box"><div class="kv-label">Spread (Sell − Cost)</div><div class="kv-val">${spread !== null ? esc(fmtRs(spread)) + ' (' + spreadPct + ')' : '—'}</div></div>
        <div class="kv-box"><div class="kv-label">Buybox Cost / Transfer</div><div class="kv-val">${esc(p.buybox_cost || 'NA')}</div></div>
        <div class="kv-box"><div class="kv-label">HSN / GST</div><div class="kv-val">${esc(p.hsn_code || '—')} / ${p.gst ? (Number(p.gst) * 100).toFixed(0) + '%' : '—'}</div></div>
        <div class="kv-box"><div class="kv-label">Dimensions (cm)</div><div class="kv-val">${esc(p.dimensions || '—')}</div></div>
        <div class="kv-box"><div class="kv-label">Weight (kg)</div><div class="kv-val">${esc(p.weight || '—')}</div></div>
        <div class="kv-box"><div class="kv-label">Monitor ID / Chat</div><div class="kv-val">${p.monitor_id ? `#${p.monitor_id} (${p.chat_id})` : 'Untracked'}</div></div>
        <div class="kv-box"><div class="kv-label">Last Checked</div><div class="kv-val" style="font-size:0.75rem">${esc(p.last_checked || '—')}</div></div>
      </div>

      <div style="display:flex;gap:8px;flex-wrap:wrap">
        <button class="btn btn-secondary btn-sm" id="btnRefreshPdp" type="button" ${!p.url ? 'disabled' : ''}>Refresh Buy Box &amp; Image</button>
        <button class="btn btn-secondary btn-sm" id="btnRefreshEmis" type="button" ${!p.sku ? 'disabled' : ''}>Refresh Live EMIS</button>
        ${p.url ? `<a class="btn btn-secondary btn-sm" href="${esc(p.url)}" target="_blank" rel="noopener">Open Snapmint ↗</a>` : ''}
      </div>

      <div class="inline-run-banner hidden" id="drawerRunBanner"></div>

      <div class="rule-box">
        <h3>Repricer Rule &amp; Manual Run Options</h3>
        <form id="drawerRuleForm" class="stack-form" style="padding:0">
          <div class="form-row-2">
            <label>Minimum Cost Price (₹)
              <input type="number" id="ruleMin" min="1" step="1" value="${minCost ?? ''}" placeholder="e.g. 48000" required>
            </label>
            <label>Step Drop (₹)
              <input type="number" id="ruleStep" min="1" step="1" value="${step}" required>
            </label>
          </div>
          <label class="checkbox-row">
            <input type="checkbox" id="ruleAuto" ${p.auto_reprice ? 'checked' : ''}>
            <span>Enable permission-first Telegram prompts when Buy Box is lost</span>
          </label>
          ${bb === 'won' ? `<div class="runner-note">Already winning Buy Box (<strong>${esc(p.seller)}</strong>). Use <strong>Dry-Run Preview</strong> to safely verify EMIS stock, live cost, and step plan. Live repricing stays paused until lost.</div>` : ''}
          <div class="form-actions" style="justify-content:flex-start">
            <button class="btn btn-primary btn-sm" type="submit">Save Rule</button>
            <button class="btn btn-warn btn-sm" type="button" id="btnDrawerDryRun" ${p.monitor_id && minCost ? '' : 'disabled'}>Dry-Run Preview</button>
            <button class="btn ${isDry ? 'btn-secondary' : 'btn-danger'} btn-sm" type="button" id="btnDrawerRunLoop" ${p.monitor_id && minCost && stockOk ? '' : 'disabled'}>
              ${isDry ? 'Test Loop (Dry-Run)' : 'Run Auto Loop'}
            </button>
            <button class="btn btn-secondary btn-sm" type="button" id="btnDrawerSendBot" ${p.monitor_id && minCost && state.data.meta.telegram_configured ? '' : 'disabled'}>Send Prompt to Bot</button>
            <button class="btn ${isDry ? 'btn-warn' : 'btn-danger'} btn-sm" type="button" id="btnLowerOnce" ${canLower ? '' : 'disabled'}>
              ${canLower ? (isDry ? `Quick Dry-Run → ${fmtRs(nextCost)}` : `Lower LIVE → ${fmtRs(nextCost)}`) : (!stockOk ? 'Blocked (Out Of Stock)' : 'Set Min Floor First')}
            </button>
          </div>
        </form>
      </div>
    `;
    updateDrawerRunBanner(p);

    if ($('btnCopySku')) {
      $('btnCopySku').onclick = () => {
        navigator.clipboard?.writeText(p.sku);
        toast('Copied SKU: ' + p.sku, 'ok');
      };
    }

    $('btnRefreshPdp').onclick = async () => {
      try {
        $('btnRefreshPdp').disabled = true;
        toast('Refreshing Snapmint page…');
        const res = await api('/api/refresh-pdp', { method: 'POST', body: JSON.stringify({ url: p.url, sku: p.sku, monitor_id: p.monitor_id }) });
        toast(`Seller: ${res.seller} (${res.price})`, 'ok');
        await loadData(true);
      } catch (e) {
        toast(e.message, 'err');
      } finally {
        if ($('btnRefreshPdp')) $('btnRefreshPdp').disabled = false;
      }
    };

    $('btnRefreshEmis').onclick = async () => {
      try {
        $('btnRefreshEmis').disabled = true;
        toast('Fetching live EMIS row…');
        const res = await api('/api/refresh-emis', { method: 'POST', body: JSON.stringify({ sku: p.sku, url: p.url, monitor_id: p.monitor_id || null }) });
        toast(`EMIS: ${res.product.stock_status} (Qty ${res.product.quantity}) • Cost ${fmtRs(res.product.cost_price)}`, 'ok');
        await loadData(true);
      } catch (e) {
        toast(e.message, 'err');
      } finally {
        if ($('btnRefreshEmis')) $('btnRefreshEmis').disabled = false;
      }
    };

    $('drawerRuleForm').onsubmit = async (ev) => {
      ev.preventDefault();
      try {
        await api('/api/rule', {
          method: 'POST',
          body: JSON.stringify({
            monitor_id: p.monitor_id || null,
            chat_id: p.chat_id || (state.data.meta.default_owner_chat_id || 842060047),
            url: p.url,
            sku: p.sku,
            title: p.title,
            min_cost_price: Number($('ruleMin').value),
            price_step: Number($('ruleStep').value),
            auto_reprice: $('ruleAuto').checked,
          }),
        });
        toast('Rule saved to snapmint_buybox.db!', 'ok');
        await loadData(true);
      } catch (e) {
        toast(e.message, 'err');
      }
    };

    if ($('btnDrawerDryRun')) {
      $('btnDrawerDryRun').onclick = async () => {
        try {
          const res = await api('/api/reprice/start', {
            method: 'POST',
            body: JSON.stringify({ target: 'single', monitor_id: p.monitor_id, mode: 'dry', notify_telegram: true }),
          });
          toast(res.message, 'ok');
          await pollRuns();
        } catch (e) { toast(e.message, 'err'); }
      };
    }

    if ($('btnDrawerRunLoop')) {
      $('btnDrawerRunLoop').onclick = async () => {
        const modeLbl = isDry ? 'DRY RUN preview loop' : 'LIVE Auto Loop (will update EMIS Cost Price!)';
        if (!confirm(`Start ${modeLbl} for ${p.sku}?\nMin Floor: ${fmtRs(minCost)} | Step: -${fmtRs(step)}`)) return;
        try {
          const res = await api('/api/reprice/start', {
            method: 'POST',
            body: JSON.stringify({ target: 'single', monitor_id: p.monitor_id, mode: 'loop', notify_telegram: true }),
          });
          toast(res.message, 'ok');
          closeDrawer();
          setView('runner');
        } catch (e) { toast(e.message, 'err'); }
      };
    }

    if ($('btnDrawerSendBot')) {
      $('btnDrawerSendBot').onclick = async () => {
        try {
          const res = await api('/api/reprice/send-prompt', {
            method: 'POST',
            body: JSON.stringify({ monitor_id: p.monitor_id }),
          });
          toast(res.message, 'ok');
        } catch (e) { toast(e.message, 'err'); }
      };
    }

    $('btnLowerOnce').onclick = async () => {
      if (!canLower) return;
      const modeLbl = isDry ? 'DRY RUN (no real EMIS change)' : 'LIVE (will UPDATE EMIS Cost Price!)';
      if (!confirm(`Confirm ${modeLbl}\n\nSKU: ${p.sku}\nCurrent Cost: ${fmtRs(cost)}\nTarget Cost: ${fmtRs(nextCost)}\nMin Floor: ${fmtRs(minCost)}\nStock: ${p.stock_status} (Qty ${p.quantity})\n\nProceed?`)) {
        return;
      }
      try {
        $('btnLowerOnce').disabled = true;
        const res = await api('/api/lower-cost', {
          method: 'POST',
          body: JSON.stringify({
            sku: p.sku,
            monitor_id: p.monitor_id || null,
            chat_id: p.chat_id || state.data?.meta?.default_owner_chat_id || 842060047,
            target_cost: nextCost,
            min_cost_price: minCost,
            expected_current_cost: cost,
          }),
        });
        toast(res.message, 'ok');
        await loadData(true);
      } catch (e) {
        toast(e.message, 'err');
      } finally {
        if ($('btnLowerOnce')) $('btnLowerOnce').disabled = false;
      }
    };
  }

  function wireEvents() {
    document.querySelectorAll('.nav-item, .bnav-item').forEach((btn) => {
      btn.addEventListener('click', () => setView(btn.dataset.view));
    });

    document.body.addEventListener('click', async (ev) => {
      const go = ev.target.closest('[data-goto]');
      if (go) { setView(go.dataset.goto, go.dataset.filter || null); return; }

      const catJump = ev.target.closest('[data-cat-jump]');
      if (catJump) {
        state.category = catJump.dataset.catJump;
        $('filterCategory').value = state.category;
        setView('catalog', 'all');
        return;
      }

      const openEl = ev.target.closest('[data-open-key]');
      if (openEl) { openProduct(openEl.dataset.openKey); return; }

      const delMon = ev.target.closest('[data-del-mon]');
      if (delMon) {
        const id = Number(delMon.dataset.delMon);
        const chatId = Number(delMon.dataset.delChat);
        if (!confirm(`Remove monitor #${id}?`)) return;
        try {
          await api('/api/monitor/delete', { method: 'POST', body: JSON.stringify({ monitor_id: id, chat_id: chatId }) });
          toast(`Removed monitor #${id}`, 'ok');
          await loadData(true);
        } catch (e) { toast(e.message, 'err'); }
        return;
      }

      const rev = ev.target.closest('[data-revoke-user]');
      if (rev) {
        const uid = Number(rev.dataset.revokeUser);
        if (!confirm(`Revoke bot access for Chat ID ${uid}?`)) return;
        try {
          await api('/api/users/revoke', { method: 'POST', body: JSON.stringify({ chat_id: uid }) });
          toast(`Revoked ${uid}`, 'ok');
          await loadData(true);
        } catch (e) { toast(e.message, 'err'); }
        return;
      }

      const stopBtn = ev.target.closest('[data-stop-run]');
      if (stopBtn) {
        const rid = Number(stopBtn.dataset.stopRun);
        try {
          const res = await api('/api/run/stop', { method: 'POST', body: JSON.stringify({ run_id: rid }) });
          toast(res.message, 'ok');
          await pollRuns();
        } catch (e) { toast(e.message, 'err'); }
        return;
      }

      const qcBtn = ev.target.closest('[data-quick-check-id]');
      if (qcBtn) {
        try {
          const res = await api('/api/check/start', { method: 'POST', body: JSON.stringify({ scope: 'single', monitor_id: Number(qcBtn.dataset.quickCheckId), notify_telegram: true }) });
          toast(res.message, 'ok');
          await pollRuns();
        } catch (e) { toast(e.message, 'err'); }
        return;
      }

      const qrBtn = ev.target.closest('[data-quick-reprice]');
      if (qrBtn) {
        const mid = Number(qrBtn.dataset.quickReprice);
        const mode = qrBtn.dataset.quickMode || 'dry';
        try {
          const res = await api('/api/reprice/start', { method: 'POST', body: JSON.stringify({ target: 'single', monitor_id: mid, mode, notify_telegram: true }) });
          toast(res.message, 'ok');
          await pollRuns();
        } catch (e) { toast(e.message, 'err'); }
        return;
      }

      const spBtn = ev.target.closest('[data-send-prompt]');
      if (spBtn) {
        try {
          const res = await api('/api/reprice/send-prompt', { method: 'POST', body: JSON.stringify({ monitor_id: Number(spBtn.dataset.sendPrompt) }) });
          toast(res.message, 'ok');
        } catch (e) { toast(e.message, 'err'); }
      }
    });

    let sTimer;
    $('catalogSearch').addEventListener('input', (e) => {
      clearTimeout(sTimer);
      sTimer = setTimeout(() => { state.search = e.target.value; state.page = 1; renderCatalog(); }, 120);
    });
    $('filterCategory').addEventListener('change', (e) => { state.category = e.target.value; state.page = 1; renderCatalog(); });
    $('filterBrand').addEventListener('change', (e) => { state.brand = e.target.value; state.page = 1; renderCatalog(); });
    $('sortBy').addEventListener('change', (e) => { state.sort = e.target.value; state.page = 1; renderCatalog(); });
    $('trackedSearch').addEventListener('input', (e) => { state.trackedSearch = e.target.value; renderTracked(); });

    $('catalogPills').addEventListener('click', (e) => {
      const pill = e.target.closest('.pill');
      if (!pill) return;
      state.filter = pill.dataset.filter;
      state.page = 1;
      renderCatalog();
    });

    $('btnLayoutGrid').onclick = () => { state.layout = 'grid'; localStorage.setItem('wexpo_layout', 'grid'); renderCatalog(); };
    $('btnLayoutTable').onclick = () => { state.layout = 'table'; localStorage.setItem('wexpo_layout', 'table'); renderCatalog(); };

    $('btnCloseDrawer').onclick = closeDrawer;
    $('drawerBackdrop').addEventListener('click', (e) => { if (e.target === $('drawerBackdrop')) closeDrawer(); });
    document.addEventListener('keydown', (e) => { if (e.key === 'Escape') { closeDrawer(); $('addMonitorModal').classList.add('hidden'); } });

    $('btnOpenAddMonitor').onclick = () => $('addMonitorModal').classList.remove('hidden');
    $('btnCloseAddModal').onclick = () => $('addMonitorModal').classList.add('hidden');
    $('btnCancelAddModal').onclick = () => $('addMonitorModal').classList.add('hidden');

    $('addMonitorForm').onsubmit = async (ev) => {
      ev.preventDefault();
      try {
        await api('/api/monitor/add', {
          method: 'POST',
          body: JSON.stringify({
            url: $('addMonUrl').value.trim(),
            sku: $('addMonSku').value.trim(),
            min_cost_price: $('addMonMin').value ? Number($('addMonMin').value) : null,
            price_step: $('addMonStep').value ? Number($('addMonStep').value) : 100,
            chat_id: Number($('addMonChat').value),
          }),
        });
        toast('Monitor added!', 'ok');
        $('addMonitorModal').classList.add('hidden');
        $('addMonitorForm').reset();
        $('addMonStep').value = '100';
        $('addMonChat').value = String(state.data?.meta?.default_owner_chat_id || 842060047);
        await loadData(true);
      } catch (e) { toast(e.message, 'err'); }
    };

    $('addUserForm').onsubmit = async (ev) => {
      ev.preventDefault();
      const cid = $('newUserChatId').value.trim();
      if (!/^-?\d+$/.test(cid)) { toast('Chat ID must be numeric', 'err'); return; }
      try {
        await api('/api/users/allow', {
          method: 'POST',
          body: JSON.stringify({ chat_id: Number(cid), label: $('newUserLabel').value.trim() }),
        });
        toast(`Authorized ${cid}`, 'ok');
        $('addUserForm').reset();
        await loadData(true);
      } catch (e) { toast(e.message, 'err'); }
    };

    $('btnSyncAll').onclick = async () => {
      const btn = $('btnSyncAll');
      try {
        btn.disabled = true;
        toast('Syncing full EMIS catalog (read-only)…');
        const res = await api('/api/sync-emis', { method: 'POST' });
        toast(`Synced ${res.count} products from EMIS!`, 'ok');
        await loadData(true);
      } catch (e) { toast(e.message, 'err'); }
      finally { btn.disabled = false; }
    };

    $('btnFetchImages').onclick = async () => {
      const btn = $('btnFetchImages');
      try {
        btn.disabled = true;
        toast('Fetching missing product images from Snapmint…');
        const res = await api('/api/fetch-images', { method: 'POST', body: JSON.stringify({ limit: 80 }) });
        toast(`Fetched ${res.fetched} new image(s) (${res.total_cached} cached)!`, 'ok');
        await loadData(true);
      } catch (e) { toast(e.message, 'err'); }
      finally { btn.disabled = false; }
    };

    $('btnExportCsv').onclick = () => {
      const url = tgInitData
        ? `${window.location.origin}/api/export-csv?initData=${encodeURIComponent(tgInitData)}`
        : '/api/export-csv';
      if (tgApp && tgInitData && typeof tgApp.openLink === 'function') {
        tgApp.openLink(url);
      } else {
        window.location.href = url;
      }
    };

    if ($('repriceMaxSteps')) $('repriceMaxSteps').addEventListener('input', (e) => { e.target.dataset.touched = '1'; });
    if ($('repriceWaitSec')) $('repriceWaitSec').addEventListener('input', (e) => { e.target.dataset.touched = '1'; });

    if ($('btnRefreshRuns')) $('btnRefreshRuns').onclick = () => pollRuns();
    if ($('btnStopAllTop')) {
      $('btnStopAllTop').onclick = async () => {
        try {
          const res = await api('/api/run/stop', { method: 'POST', body: JSON.stringify({ all: true }) });
          toast(res.message, 'ok');
          await pollRuns();
        } catch (e) { toast(e.message, 'err'); }
      };
    }

    if ($('btnQuickCheckAll')) {
      $('btnQuickCheckAll').onclick = async () => {
        try {
          const res = await api('/api/check/start', { method: 'POST', body: JSON.stringify({ scope: 'all', notify_telegram: true }) });
          toast(res.message, 'ok');
          setView('runner');
          await pollRuns();
        } catch (e) { toast(e.message, 'err'); }
      };
    }
    if ($('btnQuickCheckRuled')) {
      $('btnQuickCheckRuled').onclick = async () => {
        try {
          const res = await api('/api/check/start', { method: 'POST', body: JSON.stringify({ scope: 'ruled', notify_telegram: true }) });
          toast(res.message, 'ok');
          setView('runner');
          await pollRuns();
        } catch (e) { toast(e.message, 'err'); }
      };
    }
    if ($('btnQuickDryRuled')) {
      $('btnQuickDryRuled').onclick = async () => {
        try {
          const res = await api('/api/reprice/start', { method: 'POST', body: JSON.stringify({ target: 'all_ruled', mode: 'dry', notify_telegram: true }) });
          toast(res.message, 'ok');
          setView('runner');
          await pollRuns();
        } catch (e) { toast(e.message, 'err'); }
      };
    }

    if ($('checkStartForm')) {
      $('checkStartForm').onsubmit = async (ev) => {
        ev.preventDefault();
        try {
          const res = await api('/api/check/start', {
            method: 'POST',
            body: JSON.stringify({
              scope: $('checkScope').value,
              notify_telegram: $('checkNotifyTg').checked,
            }),
          });
          toast(res.message, 'ok');
          await pollRuns();
        } catch (e) { toast(e.message, 'err'); }
      };
    }

    if ($('repriceStartForm')) {
      $('repriceStartForm').onsubmit = async (ev) => {
        ev.preventDefault();
        const val = $('repriceTarget').value;
        const mode = $('repriceMode').value;
        const isDry = mode === 'dry' || Boolean(state.data?.meta?.dry_run);
        if (!isDry && !confirm(`Confirm LIVE repricing run (${mode})?\nReal EMIS Cost Price updates will be sent (subject to stock, Buy Box loss & Min Floor guards).`)) {
          return;
        }
        const payload = {
          mode,
          max_steps: Number($('repriceMaxSteps').value || 20),
          wait_seconds: Number($('repriceWaitSec').value || 60),
          notify_telegram: $('repriceNotifyTg').checked,
        };
        if (val.startsWith('mon:')) {
          payload.target = 'single';
          payload.monitor_id = Number(val.slice(4));
        } else {
          payload.target = val;
        }
        try {
          const res = await api('/api/reprice/start', { method: 'POST', body: JSON.stringify(payload) });
          toast(res.message, 'ok');
          await pollRuns();
        } catch (e) { toast(e.message, 'err'); }
      };
    }

    if ($('btnSendBotPrompt')) {
      $('btnSendBotPrompt').onclick = async () => {
        const val = $('repriceTarget').value;
        if (!val.startsWith('mon:')) {
          toast('Select a specific ruled product to send a permission card to Telegram.', 'err');
          return;
        }
        try {
          const res = await api('/api/reprice/send-prompt', {
            method: 'POST',
            body: JSON.stringify({
              monitor_id: Number(val.slice(4)),
              max_steps: Number($('repriceMaxSteps').value || 20),
            }),
          });
          toast(res.message, 'ok');
        } catch (e) { toast(e.message, 'err'); }
      };
    }
  }

  initTheme();
  wireEvents();
  loadData();
})();
