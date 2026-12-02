/**
 * Grocery Hub Price-History & Diagnostics Panel (<grocery-hub-panel>)
 *
 * Self-contained ES module Web Component with zero external CDN dependencies.
 * Implements all five §15 views (Product Explorer, Merchant Comparison, Quotes,
 * Mapping Manager, Health) with interactive SVG charts, promo diamond markers,
 * availability gap breaks, unit-price toggle, and EN / es-CO i18n toggle.
 */

const I18N = {
  en: {
    title: "Grocery Hub",
    subtitle: "Colombian Price History & Basket Optimizer",
    refresh: "Refresh",
    loading: "Loading data...",
    errorPrefix: "Failed to load data",
    tabs: {
      explorer: "Product Explorer",
      comparison: "Merchant Comparison",
      quotes: "Quotes & Savings",
      mappings: "Mapping Manager",
      health: "Health & Budget",
    },
    explorer: {
      selectProduct: "Tracked Grocy Product",
      searchPlaceholder: "Filter products...",
      noProducts: "No tracked Grocy products mapped yet.",
      noHistory: "No price observations recorded for this product yet.",
      metricPrice: "Shelf Price (COP)",
      metricUnit: "Unit Price (Normalized)",
      promoMarker: "Promo",
      gapMarker: "Unavailable / Undeliverable",
      minPrice: "Min",
      avgPrice: "Average",
      maxPrice: "Max",
      median90d: "90d Median",
      latestPrice: "Latest",
      lastChange: "Last Change",
      pctVsMedian: "vs 90d Median",
      observations: "Obs",
      seriesTitle: "Price & Unit-Price History",
      chartHint: "Hover points for details • Diamonds = promos • Dashed breaks = unavailable/undeliverable",
    },
    comparison: {
      title: "Cross-Merchant Comparison",
      merchant: "Merchant",
      sku: "SKU / Product",
      price: "Price",
      unitPrice: "Unit Price",
      vsBest: "vs Best Unit",
      vsMedian: "vs 90d Median",
      matchLevel: "Match",
      status: "Availability",
      deliverable: "Deliverable",
      unavailable: "Unavailable",
      undeliverable: "Undeliverable",
      bestBadge: "Best Unit",
      promoBadge: "Promo",
      noData: "No merchant comparison entries for this product.",
    },
    quotes: {
      title: "Quote History & Single-Merchant Savings",
      noQuotes: "No quotes recorded yet.",
      quoteId: "Quote",
      status: "Status",
      total: "Optimized Total",
      bestSingle: "Best Single-Merchant",
      savings: "Savings",
      merchants: "Merchants",
      items: "Items",
      shipping: "Shipping",
      subtotal: "Subtotal",
      freeGap: "Free shipping gap",
      unfulfilled: "Unfulfilled",
      noSingleBaseline: "No single merchant covers all items",
    },
    mappings: {
      title: "SKU Mapping Manager",
      filterAll: "All",
      filterActive: "Active",
      filterPending: "Pending Review",
      product: "Grocy Product",
      merchant: "Merchant",
      sku: "Merchant SKU",
      level: "Match Level",
      confirmedBy: "Source",
      status: "Status",
      latestPrice: "Latest Price",
      action: "Action",
      active: "Active",
      pending: "Pending",
      inactive: "Superseded",
      confirmBtn: "Confirm",
      rejectBtn: "Reject",
      actionSent: "Sent to grocery_hub.resolve_mapping",
      noMappings: "No SKU mappings found.",
      serviceHint: "Mutations execute through HA service grocery_hub.resolve_mapping",
    },
    health: {
      title: "Merchant Rate Limits, Budgets & Drift Canaries",
      noHealth: "No merchant health data available.",
      dailyBudget: "Daily Budget",
      remaining: "remaining",
      circuitState: "Circuit Breaker",
      failures: "Consecutive Failures",
      lastSuccess: "Last Success",
      lastFailure: "Last Failure",
      canary: "Schema-Drift Canary",
      canaryOk: "Healthy",
      canaryDrift: "Schema Drift",
      canaryError: "Error",
      canaryUnknown: "Not Run",
      refreshWindow: "Nightly Window (01:00–05:00 Bogota)",
      windowOpen: "Active",
      windowClosed: "Outside Window",
      auditTitle: "Recent Scrubbed Audit Log",
      noAudit: "No audit events recorded.",
    },
  },
  "es-CO": {
    title: "Grocery Hub",
    subtitle: "Historial de Precios y Optimizador de Canasta",
    refresh: "Actualizar",
    loading: "Cargando datos...",
    errorPrefix: "Error al cargar datos",
    tabs: {
      explorer: "Explorador",
      comparison: "Comparación",
      quotes: "Cotizaciones",
      mappings: "Mapeos SKU",
      health: "Salud y Cupo",
    },
    explorer: {
      selectProduct: "Producto Grocy rastreado",
      searchPlaceholder: "Filtrar productos...",
      noProducts: "Aún no hay productos Grocy mapeados.",
      noHistory: "Aún no hay observaciones de precio para este producto.",
      metricPrice: "Precio (COP)",
      metricUnit: "Precio por Unidad",
      promoMarker: "Promoción",
      gapMarker: "No disponible / Sin entrega",
      minPrice: "Mínimo",
      avgPrice: "Promedio",
      maxPrice: "Máximo",
      median90d: "Mediana 90d",
      latestPrice: "Último",
      lastChange: "Último cambio",
      pctVsMedian: "vs Mediana 90d",
      observations: "Obs",
      seriesTitle: "Historial de Precio y Precio Unitario",
      chartHint: "Pase el cursor para ver detalles • Rombos = promoción • Cortes punteados = sin disponibilidad",
    },
    comparison: {
      title: "Comparación entre Comercios",
      merchant: "Comercio",
      sku: "SKU / Producto",
      price: "Precio",
      unitPrice: "Precio Unitario",
      vsBest: "vs Mejor Unidad",
      vsMedian: "vs Mediana 90d",
      matchLevel: "Coincidencia",
      status: "Disponibilidad",
      deliverable: "Entregable",
      unavailable: "Agotado",
      undeliverable: "Sin cobertura",
      bestBadge: "Mejor Unidad",
      promoBadge: "Promo",
      noData: "No hay comparación disponible para este producto.",
    },
    quotes: {
      title: "Historial de Cotizaciones y Ahorro",
      noQuotes: "Aún no hay cotizaciones registradas.",
      quoteId: "Cotización",
      status: "Estado",
      total: "Total Optimizado",
      bestSingle: "Mejor Comercio Único",
      savings: "Ahorro",
      merchants: "Comercios",
      items: "Artículos",
      shipping: "Domicilio",
      subtotal: "Subtotal",
      freeGap: "Falta para envío gratis",
      unfulfilled: "Sin cobertura",
      noSingleBaseline: "Ningún comercio único cubre todos los ítems",
    },
    mappings: {
      title: "Gestor de Mapeos SKU",
      filterAll: "Todos",
      filterActive: "Activos",
      filterPending: "Pendientes",
      product: "Producto Grocy",
      merchant: "Comercio",
      sku: "SKU Comercio",
      level: "Nivel",
      confirmedBy: "Origen",
      status: "Estado",
      latestPrice: "Último Precio",
      action: "Acción",
      active: "Activo",
      pending: "Pendiente",
      inactive: "Reemplazado",
      confirmBtn: "Confirmar",
      rejectBtn: "Rechazar",
      actionSent: "Enviado a grocery_hub.resolve_mapping",
      noMappings: "No se encontraron mapeos SKU.",
      serviceHint: "Los cambios se envían mediante el servicio grocery_hub.resolve_mapping",
    },
    health: {
      title: "Límites de Tasa, Cupo Diario y Canarios",
      noHealth: "No hay datos de salud disponibles.",
      dailyBudget: "Cupo Diario",
      remaining: "disponibles",
      circuitState: "Circuit Breaker",
      failures: "Fallos consecutivos",
      lastSuccess: "Último éxito",
      lastFailure: "Último fallo",
      canary: "Canario de Esquema",
      canaryOk: "Saludable",
      canaryDrift: "Deriva detectada",
      canaryError: "Error",
      canaryUnknown: "Sin ejecutar",
      refreshWindow: "Ventana Nocturna (01:00–05:00 Bogotá)",
      windowOpen: "Activa",
      windowClosed: "Fuera de ventana",
      auditTitle: "Registro de Auditoría Reciente",
      noAudit: "No hay eventos de auditoría.",
    },
  },
};

const SERIES_COLORS = [
  "#03a9f4",
  "#4caf50",
  "#ff9800",
  "#e91e63",
  "#9c27b0",
  "#009688",
];

function formatCop(centavos, showCentavos = null) {
  if (centavos === null || centavos === undefined || Number.isNaN(Number(centavos))) {
    return "—";
  }
  const num = Math.trunc(Number(centavos));
  const sign = num < 0 ? "-" : "";
  const absVal = Math.abs(num);
  const pesos = Math.floor(absVal / 100);
  const rem = absVal % 100;
  const grouped = String(pesos).replace(/\B(?=(\d{3})+(?!\d))/g, ".");
  const includeDec = showCentavos === null ? rem !== 0 : Boolean(showCentavos);
  if (includeDec) {
    return `${sign}$${grouped},${String(rem).padStart(2, "0")}`;
  }
  return `${sign}$${grouped}`;
}

function formatShortDate(isoStr, locale = "es-CO") {
  if (!isoStr) return "—";
  const d = new Date(isoStr);
  if (Number.isNaN(d.getTime())) return String(isoStr);
  try {
    return d.toLocaleDateString(locale, {
      month: "short",
      day: "numeric",
      timeZone: "America/Bogota",
    });
  } catch {
    return isoStr.slice(0, 10);
  }
}

function formatDateTime(isoStr, locale = "es-CO") {
  if (!isoStr) return "—";
  const d = new Date(isoStr);
  if (Number.isNaN(d.getTime())) return String(isoStr);
  try {
    return d.toLocaleString(locale, {
      dateStyle: "short",
      timeStyle: "short",
      timeZone: "America/Bogota",
    });
  } catch {
    return isoStr.slice(0, 16).replace("T", " ");
  }
}

function escapeHtml(text) {
  return String(text ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

class GroceryHubPanel extends HTMLElement {
  constructor() {
    super();
    this.attachShadow({ mode: "open" });
    this._hass = null;
    this._narrow = false;
    this._panel = null;
    this._route = null;
    this._initialized = false;
    this._lang = "en";
    this._activeTab = "explorer";
    this._metricMode = "price"; // "price" | "unit_price_norm"
    this._productFilter = "";
    this._mappingFilter = "all";
    this._hiddenSeries = new Set();

    this._selectedProductId = null;
    this._productsData = null;
    this._historyData = null;
    this._comparisonData = null;
    this._quotesData = null;
    this._mappingsData = null;
    this._healthData = null;

    this._loading = false;
    this._error = null;
    this._toast = null;
    this._hoverInfo = null;
  }

  set hass(value) {
    const first = this._hass === null;
    this._hass = value;
    if (first && value?.language && String(value.language).toLowerCase().startsWith("es")) {
      this._lang = "es-CO";
    }
    if (!this._initialized && value) {
      this._initialized = true;
      this._loadAll();
    } else if (!this.shadowRoot.innerHTML) {
      this._render();
    }
  }

  get hass() {
    return this._hass;
  }

  set narrow(value) {
    this._narrow = Boolean(value);
    this._render();
  }

  set panel(value) {
    this._panel = value;
  }

  set route(value) {
    this._route = value;
  }

  connectedCallback() {
    if (!this.shadowRoot.innerHTML) {
      this._render();
    }
  }

  _t() {
    return I18N[this._lang] || I18N.en;
  }

  async _apiGet(path) {
    const cleanPath = path.startsWith("/") ? path.slice(1) : path;
    if (this._hass && typeof this._hass.callApi === "function") {
      return await this._hass.callApi("GET", cleanPath);
    }
    if (this._hass && typeof this._hass.fetchWithAuth === "function") {
      const resp = await this._hass.fetchWithAuth(`/api/${cleanPath}`);
      if (!resp.ok) {
        throw new Error(`HTTP ${resp.status}`);
      }
      return await resp.json();
    }
    const token = this._hass?.auth?.data?.access_token;
    const headers = token ? { Authorization: `Bearer ${token}` } : {};
    const resp = await fetch(`/api/${cleanPath}`, { headers });
    if (!resp.ok) {
      throw new Error(`HTTP ${resp.status}`);
    }
    return await resp.json();
  }

  async _callResolveMapping(grocyProductId, merchantId, skuId, action) {
    if (!this._hass || typeof this._hass.callService !== "function") {
      this._toast = this._t().mappings.serviceHint;
      this._render();
      return;
    }
    try {
      await this._hass.callService("grocery_hub", "resolve_mapping", {
        grocy_product_id: grocyProductId,
        merchant_id: merchantId,
        sku_id: skuId,
        decision: action,
      });
      this._toast = this._t().mappings.actionSent;
      await this._loadMappings();
      await this._loadProducts();
    } catch (err) {
      this._error = `${this._t().errorPrefix}: ${err?.message || err}`;
      this._render();
    }
  }

  async _loadAll() {
    this._loading = true;
    this._error = null;
    this._render();
    try {
      await this._loadProducts();
      await Promise.all([
        this._loadSelectedProductDetails(),
        this._loadQuotes(),
        this._loadMappings(),
        this._loadHealth(),
      ]);
    } catch (err) {
      this._error = `${this._t().errorPrefix}: ${err?.message || err}`;
    } finally {
      this._loading = false;
      this._render();
    }
  }

  async _loadProducts() {
    const payload = await this._apiGet("grocery_hub/products");
    this._productsData = payload;
    const list = payload?.products || [];
    if (
      list.length > 0 &&
      (this._selectedProductId === null ||
        !list.some((p) => Number(p.grocy_product_id) === Number(this._selectedProductId)))
    ) {
      this._selectedProductId = Number(list[0].grocy_product_id);
    }
  }

  async _loadSelectedProductDetails() {
    if (this._selectedProductId === null) {
      this._historyData = null;
      this._comparisonData = null;
      return;
    }
    const pid = encodeURIComponent(String(this._selectedProductId));
    const [history, comparison] = await Promise.all([
      this._apiGet(`grocery_hub/products/${pid}/history`),
      this._apiGet(`grocery_hub/products/${pid}/comparison`),
    ]);
    this._historyData = history;
    this._comparisonData = comparison;
  }

  async _loadQuotes() {
    this._quotesData = await this._apiGet("grocery_hub/quotes");
  }

  async _loadMappings() {
    this._mappingsData = await this._apiGet("grocery_hub/mappings");
  }

  async _loadHealth() {
    this._healthData = await this._apiGet("grocery_hub/health");
  }

  async _selectProduct(productId) {
    this._selectedProductId = Number(productId);
    this._hiddenSeries.clear();
    this._hoverInfo = null;
    this._loading = true;
    this._render();
    try {
      await this._loadSelectedProductDetails();
    } catch (err) {
      this._error = `${this._t().errorPrefix}: ${err?.message || err}`;
    } finally {
      this._loading = false;
      this._render();
    }
  }

  _toggleMenu() {
    this.dispatchEvent(new CustomEvent("hass-toggle-menu", { bubbles: true, composed: true }));
  }

  _buildChartSvg(seriesList) {
    const t = this._t();
    const visible = seriesList.filter((s) => !this._hiddenSeries.has(String(s.sku_id)));
    const allPoints = [];
    for (const s of visible) {
      for (const pt of s.series || []) {
        const yVal =
          this._metricMode === "unit_price_norm"
            ? pt.unit_price_norm ?? pt.price
            : pt.price;
        const tsMs = Date.parse(pt.ts);
        if (!Number.isNaN(tsMs) && yVal !== null && yVal !== undefined) {
          allPoints.push({ s, pt, tsMs, yVal: Number(yVal) });
        }
      }
    }

    if (allPoints.length === 0) {
      return `<div class="empty">${escapeHtml(t.explorer.noHistory)}</div>`;
    }

    const width = 820;
    const height = 310;
    const padL = 78;
    const padR = 24;
    const padT = 20;
    const padB = 42;
    const plotW = width - padL - padR;
    const plotH = height - padT - padB;

    let minT = Math.min(...allPoints.map((p) => p.tsMs));
    let maxT = Math.max(...allPoints.map((p) => p.tsMs));
    if (minT === maxT) {
      minT -= 86_400_000;
      maxT += 86_400_000;
    }

    let minY = Math.min(...allPoints.map((p) => p.yVal));
    let maxY = Math.max(...allPoints.map((p) => p.yVal));
    if (minY === maxY) {
      minY = Math.max(0, Math.floor(minY * 0.9));
      maxY = Math.ceil(maxY * 1.1) + 100;
    } else {
      const margin = Math.max(100, Math.round((maxY - minY) * 0.12));
      minY = Math.max(0, minY - margin);
      maxY = maxY + margin;
    }

    const mapX = (tsMs) => padL + ((tsMs - minT) / (maxT - minT)) * plotW;
    const mapY = (val) => padT + plotH - ((val - minY) / (maxY - minY)) * plotH;

    // Horizontal gridlines & Y ticks
    const yTicks = 5;
    let gridSvg = "";
    for (let i = 0; i <= yTicks; i += 1) {
      const ratio = i / yTicks;
      const val = Math.round(minY + ratio * (maxY - minY));
      const y = mapY(val).toFixed(1);
      gridSvg += `<line x1="${padL}" y1="${y}" x2="${width - padR}" y2="${y}" class="grid-line" />`;
      gridSvg += `<text x="${padL - 8}" y="${Number(y) + 4}" text-anchor="end" class="axis-label">${escapeHtml(formatCop(val, false))}</text>`;
    }

    // X ticks
    const xTicks = 5;
    for (let i = 0; i <= xTicks; i += 1) {
      const ts = minT + (i / xTicks) * (maxT - minT);
      const x = mapX(ts).toFixed(1);
      const label = formatShortDate(new Date(ts).toISOString(), this._lang);
      gridSvg += `<line x1="${x}" y1="${padT}" x2="${x}" y2="${padT + plotH}" class="grid-line-v" />`;
      gridSvg += `<text x="${x}" y="${height - 12}" text-anchor="middle" class="axis-label">${escapeHtml(label)}</text>`;
    }

    // Series polylines with availability-gap breaks + promo diamond markers + hit circles
    let pathsSvg = "";
    const plottedPoints = [];
    seriesList.forEach((s, idx) => {
      if (this._hiddenSeries.has(String(s.sku_id))) return;
      const color = SERIES_COLORS[idx % SERIES_COLORS.length];
      const pts = (s.series || []).map((pt) => {
        const yVal =
          this._metricMode === "unit_price_norm"
            ? pt.unit_price_norm ?? pt.price
            : pt.price;
        const tsMs = Date.parse(pt.ts);
        const x = mapX(tsMs);
        const y = mapY(Number(yVal));
        const isGap = Boolean(pt.availability_gap) || pt.available === false || pt.deliverable === false;
        return { pt, x, y, yVal: Number(yVal), isGap };
      });

      // Split into contiguous available+deliverable segments
      const segments = [];
      let current = [];
      let lastAvailable = null;
      for (const item of pts) {
        if (item.isGap) {
          if (current.length > 0) {
            segments.push(current);
            current = [];
          }
          if (lastAvailable !== null) {
            // Dashed gap bridge to indicate outage/undeliverability period
            pathsSvg += `<line x1="${lastAvailable.x.toFixed(1)}" y1="${lastAvailable.y.toFixed(1)}" x2="${item.x.toFixed(1)}" y2="${item.y.toFixed(1)}" stroke="${color}" stroke-width="1.8" stroke-dasharray="5,5" opacity="0.55" />`;
          }
        } else {
          if (lastAvailable !== null && current.length === 0) {
            pathsSvg += `<line x1="${lastAvailable.x.toFixed(1)}" y1="${lastAvailable.y.toFixed(1)}" x2="${item.x.toFixed(1)}" y2="${item.y.toFixed(1)}" stroke="${color}" stroke-width="1.8" stroke-dasharray="5,5" opacity="0.55" />`;
          }
          current.push(item);
          lastAvailable = item;
        }
      }
      if (current.length > 0) {
        segments.push(current);
      }

      for (const seg of segments) {
        if (seg.length >= 2) {
          const d = seg
            .map((p, i) => `${i === 0 ? "M" : "L"}${p.x.toFixed(1)},${p.y.toFixed(1)}`)
            .join(" ");
          pathsSvg += `<path d="${d}" fill="none" stroke="${color}" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" />`;
        }
      }

      // Draw point markers (diamonds for promo, hollow X for gaps, circles otherwise)
      for (const item of pts) {
        const cx = item.x.toFixed(1);
        const cy = item.y.toFixed(1);
        const pIndex = plottedPoints.length;
        plottedPoints.push({
          merchant: s.merchant_id,
          skuName: s.name,
          color,
          pt: item.pt,
          x: item.x,
          y: item.y,
          yVal: item.yVal,
          isGap: item.isGap,
        });

        if (item.isGap) {
          pathsSvg += `<circle cx="${cx}" cy="${cy}" r="5" fill="var(--card-background-color, #1e1e1e)" stroke="${color}" stroke-width="2" />`;
          pathsSvg += `<path d="M${(item.x - 3).toFixed(1)},${(item.y - 3).toFixed(1)} L${(item.x + 3).toFixed(1)},${(item.y + 3).toFixed(1)} M${(item.x + 3).toFixed(1)},${(item.y - 3).toFixed(1)} L${(item.x - 3).toFixed(1)},${(item.y + 3).toFixed(1)}" stroke="var(--error-color, #ef5350)" stroke-width="1.8" />`;
        } else if (item.pt.promo) {
          const r = 6;
          const diamond = `${item.x.toFixed(1)},${(item.y - r).toFixed(1)} ${(item.x + r).toFixed(1)},${item.y.toFixed(1)} ${item.x.toFixed(1)},${(item.y + r).toFixed(1)} ${(item.x - r).toFixed(1)},${item.y.toFixed(1)}`;
          pathsSvg += `<polygon points="${diamond}" fill="#ff9800" stroke="${color}" stroke-width="1.8" />`;
        } else {
          pathsSvg += `<circle cx="${cx}" cy="${cy}" r="3.8" fill="${color}" stroke="var(--card-background-color, #1e1e1e)" stroke-width="1.5" />`;
        }

        // Invisible larger hit target for reliable hover tooltip
        pathsSvg += `<circle cx="${cx}" cy="${cy}" r="12" fill="transparent" class="pt-hit" data-pt-idx="${pIndex}" />`;
      }
    });

    this._plottedPoints = plottedPoints;

    return `
      <div class="chart-wrap">
        <svg viewBox="0 0 ${width} ${height}" class="price-svg" role="img" aria-label="${escapeHtml(t.explorer.seriesTitle)}">
          ${gridSvg}
          <line x1="${padL}" y1="${padT}" x2="${padL}" y2="${padT + plotH}" class="axis-line" />
          <line x1="${padL}" y1="${padT + plotH}" x2="${width - padR}" y2="${padT + plotH}" class="axis-line" />
          ${pathsSvg}
        </svg>
        <div class="tooltip" id="chart-tooltip" style="display:none"></div>
      </div>
    `;
  }

  _renderExplorer() {
    const t = this._t();
    const products = this._productsData?.products || [];
    if (products.length === 0) {
      return `<div class="card"><div class="empty">${escapeHtml(t.explorer.noProducts)}</div></div>`;
    }

    const filterNorm = this._productFilter.trim().toLowerCase();
    const filteredProducts = filterNorm
      ? products.filter(
          (p) =>
            String(p.name || "").toLowerCase().includes(filterNorm) ||
            String(p.grocy_product_id).includes(filterNorm) ||
            (p.merchants || []).some((m) => String(m).toLowerCase().includes(filterNorm))
        )
      : products;

    const optionsHtml = (filteredProducts.length > 0 ? filteredProducts : products)
      .map((p) => {
        const selected = Number(p.grocy_product_id) === Number(this._selectedProductId) ? "selected" : "";
        const priceTxt = p.latest_min_price_formatted || formatCop(p.latest_min_price);
        return `<option value="${p.grocy_product_id}" ${selected}>${escapeHtml(p.name)} (${escapeHtml(priceTxt)})</option>`;
      })
      .join("");

    const seriesList = this._historyData?.series || [];
    const chartHtml = this._buildChartSvg(seriesList);

    const legendHtml = seriesList
      .map((s, idx) => {
        const color = SERIES_COLORS[idx % SERIES_COLORS.length];
        const hidden = this._hiddenSeries.has(String(s.sku_id));
        return `
          <button class="legend-chip ${hidden ? "is-muted" : ""}" data-toggle-series="${escapeHtml(s.sku_id)}">
            <span class="swatch" style="background:${color}"></span>
            <span>${escapeHtml(s.merchant_id)} · ${escapeHtml(s.name)}</span>
          </button>
        `;
      })
      .join("");

    const statsCards = seriesList
      .map((s, idx) => {
        const st = s.stats;
        if (!st) return "";
        const color = SERIES_COLORS[idx % SERIES_COLORS.length];
        const pct = st.pct_vs_median_90d;
        const pctLabel =
          pct === null || pct === undefined
            ? "—"
            : `${pct > 0 ? "+" : ""}${pct}%`;
        const pctClass = pct !== null && pct !== undefined && pct < 0 ? "good" : pct > 0 ? "warn" : "";
        const delta = st.last_change_delta;
        const deltaLabel =
          delta === null || delta === undefined
            ? "—"
            : `${delta > 0 ? "+" : ""}${formatCop(delta)}`;
        return `
          <div class="stat-card" style="border-top: 3px solid ${color}">
            <div class="stat-head">
              <strong>${escapeHtml(s.merchant_id)}</strong>
              <span class="pill">${escapeHtml(st.count)} ${escapeHtml(t.explorer.observations)}</span>
            </div>
            <div class="stat-sub">${escapeHtml(s.name)}</div>
            <div class="stat-grid">
              <div><span>${escapeHtml(t.explorer.latestPrice)}</span><strong>${escapeHtml(st.latest_price_formatted || formatCop(st.latest_price))}</strong></div>
              <div><span>${escapeHtml(t.explorer.minPrice)}</span><strong>${escapeHtml(st.min_price_formatted || formatCop(st.min_price))}</strong></div>
              <div><span>${escapeHtml(t.explorer.avgPrice)}</span><strong>${escapeHtml(st.avg_price_formatted || formatCop(st.avg_price))}</strong></div>
              <div><span>${escapeHtml(t.explorer.maxPrice)}</span><strong>${escapeHtml(st.max_price_formatted || formatCop(st.max_price))}</strong></div>
              <div><span>${escapeHtml(t.explorer.median90d)}</span><strong>${escapeHtml(st.median_90d_formatted || formatCop(st.median_90d))}</strong></div>
              <div><span>${escapeHtml(t.explorer.pctVsMedian)}</span><strong class="${pctClass}">${escapeHtml(pctLabel)}</strong></div>
              <div><span>${escapeHtml(t.explorer.lastChange)}</span><strong>${escapeHtml(deltaLabel)}</strong></div>
              <div><span>${escapeHtml(formatShortDate(st.last_change_at, this._lang))}</span><strong>${escapeHtml(s.norm_unit ? `/${s.norm_unit}` : "")}</strong></div>
            </div>
          </div>
        `;
      })
      .join("");

    return `
      <div class="card">
        <div class="toolbar">
          <div class="field">
            <label for="product-filter">${escapeHtml(t.explorer.selectProduct)}</label>
            <div class="row-gap">
              <input id="product-filter" type="search" value="${escapeHtml(this._productFilter)}" placeholder="${escapeHtml(t.explorer.searchPlaceholder)}" />
              <select id="product-select">${optionsHtml}</select>
            </div>
          </div>
          <div class="segmented" role="group">
            <button class="${this._metricMode === "price" ? "active" : ""}" data-metric="price">${escapeHtml(t.explorer.metricPrice)}</button>
            <button class="${this._metricMode === "unit_price_norm" ? "active" : ""}" data-metric="unit_price_norm">${escapeHtml(t.explorer.metricUnit)}</button>
          </div>
        </div>
        <div class="chart-meta">
          <span class="hint">${escapeHtml(t.explorer.chartHint)}</span>
          <div class="legend">${legendHtml}</div>
        </div>
        ${chartHtml}
      </div>
      <div class="stats-grid">${statsCards}</div>
    `;
  }

  _renderComparison() {
    const t = this._t();
    const rows = this._comparisonData?.entries || [];
    if (rows.length === 0) {
      return `<div class="card"><div class="empty">${escapeHtml(t.comparison.noData)}</div></div>`;
    }

    const bodyHtml = rows
      .map((row) => {
        const statusText = !row.available
          ? t.comparison.unavailable
          : !row.deliverable
          ? t.comparison.undeliverable
          : t.comparison.deliverable;
        const statusClass = row.available && row.deliverable ? "ok" : "bad";
        const pctBest =
          row.pct_above_best_unit_price === null || row.pct_above_best_unit_price === undefined
            ? "—"
            : `+${row.pct_above_best_unit_price}%`;
        const pctMed =
          row.pct_vs_median_90d === null || row.pct_vs_median_90d === undefined
            ? "—"
            : `${row.pct_vs_median_90d > 0 ? "+" : ""}${row.pct_vs_median_90d}%`;

        return `
          <tr>
            <td><strong>${escapeHtml(row.merchant_id)}</strong></td>
            <td>
              <div>${escapeHtml(row.name)}</div>
              <small class="muted">${escapeHtml(row.sku)}${row.brand ? ` · ${escapeHtml(row.brand)}` : ""}</small>
            </td>
            <td>
              <strong>${escapeHtml(row.price_formatted || formatCop(row.price))}</strong>
              ${row.promo ? `<span class="badge warn">${escapeHtml(t.comparison.promoBadge)}</span>` : ""}
            </td>
            <td>
              <strong>${escapeHtml(row.unit_price_norm_formatted || formatCop(row.unit_price_norm))}</strong>
              ${row.norm_unit ? `<small class="muted">/${escapeHtml(row.norm_unit)}</small>` : ""}
              ${row.is_best_unit_price ? `<span class="badge ok">${escapeHtml(t.comparison.bestBadge)}</span>` : ""}
            </td>
            <td>${escapeHtml(pctBest)}</td>
            <td>${escapeHtml(pctMed)}</td>
            <td><span class="pill">${escapeHtml(row.match_level)}</span></td>
            <td><span class="badge ${statusClass}">${escapeHtml(statusText)}</span></td>
          </tr>
        `;
      })
      .join("");

    return `
      <div class="card">
        <h3>${escapeHtml(t.comparison.title)} — ${escapeHtml(this._comparisonData?.product_name || "")}</h3>
        <div class="table-scroll">
          <table>
            <thead>
              <tr>
                <th>${escapeHtml(t.comparison.merchant)}</th>
                <th>${escapeHtml(t.comparison.sku)}</th>
                <th>${escapeHtml(t.comparison.price)}</th>
                <th>${escapeHtml(t.comparison.unitPrice)}</th>
                <th>${escapeHtml(t.comparison.vsBest)}</th>
                <th>${escapeHtml(t.comparison.vsMedian)}</th>
                <th>${escapeHtml(t.comparison.matchLevel)}</th>
                <th>${escapeHtml(t.comparison.status)}</th>
              </tr>
            </thead>
            <tbody>${bodyHtml}</tbody>
          </table>
        </div>
      </div>
    `;
  }

  _renderQuotes() {
    const t = this._t();
    const quotes = this._quotesData?.quotes || [];
    if (quotes.length === 0) {
      return `<div class="card"><div class="empty">${escapeHtml(t.quotes.noQuotes)}</div></div>`;
    }

    const cards = quotes
      .map((q) => {
        const bestSingle = q.best_single_merchant;
        const savingsHtml =
          bestSingle && q.savings !== null && q.savings !== undefined
            ? `<strong class="good">${escapeHtml(q.savings_formatted || formatCop(q.savings))} (${escapeHtml(q.savings_pct ?? 0)}%)</strong>`
            : `<span class="muted">${escapeHtml(t.quotes.noSingleBaseline)}</span>`;

        const merchantsHtml = (q.per_merchant || [])
          .map(
            (mp) => `
            <div class="subcard">
              <div class="row-between">
                <strong>${escapeHtml(mp.merchant)}</strong>
                <span>${escapeHtml(mp.items?.length || 0)} ${escapeHtml(t.quotes.items)}</span>
              </div>
              <div class="muted small">
                ${escapeHtml(t.quotes.subtotal)}: ${escapeHtml(mp.subtotal_formatted || formatCop(mp.subtotal))} ·
                ${escapeHtml(t.quotes.shipping)}: ${escapeHtml(mp.shipping_fee_formatted || formatCop(mp.shipping_fee))}
                ${mp.eta ? ` · ${escapeHtml(mp.eta)}` : ""}
              </div>
              ${
                mp.free_shipping_gap > 0
                  ? `<div class="muted small">${escapeHtml(t.quotes.freeGap)}: ${escapeHtml(mp.free_shipping_gap_formatted || formatCop(mp.free_shipping_gap))}</div>`
                  : ""
              }
            </div>
          `
          )
          .join("");

        return `
          <div class="card">
            <div class="row-between">
              <div>
                <strong>${escapeHtml(t.quotes.quoteId)} ${escapeHtml(q.id)}</strong>
                <span class="muted small"> · ${escapeHtml(formatDateTime(q.created_at, this._lang))}</span>
              </div>
              <span class="pill">${escapeHtml(q.status)}</span>
            </div>
            <div class="quote-kpis">
              <div><span>${escapeHtml(t.quotes.total)}</span><strong>${escapeHtml(q.total_formatted || formatCop(q.total))}</strong></div>
              <div><span>${escapeHtml(t.quotes.bestSingle)}</span><strong>${bestSingle ? `${escapeHtml(bestSingle.merchant_id)} · ${escapeHtml(bestSingle.total_formatted || formatCop(bestSingle.total))}` : "—"}</strong></div>
              <div><span>${escapeHtml(t.quotes.savings)}</span>${savingsHtml}</div>
            </div>
            <div class="subcards">${merchantsHtml}</div>
            ${
              q.unfulfilled && q.unfulfilled.length > 0
                ? `<div class="warn-line">${escapeHtml(t.quotes.unfulfilled)}: ${q.unfulfilled.map((u) => escapeHtml(`${u.demand_id} (${u.reason})`)).join(", ")}</div>`
                : ""
            }
          </div>
        `;
      })
      .join("");

    return `<div>${cards}</div>`;
  }

  _renderMappings() {
    const t = this._t();
    const allRows = this._mappingsData?.mappings || [];
    const rows =
      this._mappingFilter === "all"
        ? allRows
        : allRows.filter((r) => r.review_status === this._mappingFilter);

    const bodyHtml =
      rows.length === 0
        ? `<tr><td colspan="8" class="empty">${escapeHtml(t.mappings.noMappings)}</td></tr>`
        : rows
            .map((r) => {
              const badgeCls =
                r.review_status === "active" ? "ok" : r.review_status === "pending" ? "warn" : "muted";
              const statusTxt = t.mappings[r.review_status] || r.review_status;
              const actionHtml =
                r.review_status === "pending"
                  ? `
                    <button class="btn-sm ok" data-resolve-map="${r.grocy_product_id}:${escapeHtml(r.merchant_id)}:${r.sku_id}:confirm">${escapeHtml(t.mappings.confirmBtn)}</button>
                    <button class="btn-sm bad" data-resolve-map="${r.grocy_product_id}:${escapeHtml(r.merchant_id)}:${r.sku_id}:reject">${escapeHtml(t.mappings.rejectBtn)}</button>
                  `
                  : "—";

              return `
                <tr>
                  <td><strong>${escapeHtml(r.product_name)}</strong> <small class="muted">#${escapeHtml(r.grocy_product_id)}</small></td>
                  <td>${escapeHtml(r.merchant_id)}</td>
                  <td><div>${escapeHtml(r.sku_name)}</div><small class="muted">${escapeHtml(r.sku)}</small></td>
                  <td><span class="pill">${escapeHtml(r.level)}</span></td>
                  <td>${escapeHtml(r.confirmed_by)}</td>
                  <td><span class="badge ${badgeCls}">${escapeHtml(statusTxt)}</span></td>
                  <td>${escapeHtml(r.latest_price_formatted || formatCop(r.latest_price))}</td>
                  <td class="actions">${actionHtml}</td>
                </tr>
              `;
            })
            .join("");

    return `
      <div class="card">
        <div class="row-between wrap">
          <h3>${escapeHtml(t.mappings.title)}</h3>
          <div class="segmented">
            <button class="${this._mappingFilter === "all" ? "active" : ""}" data-map-filter="all">${escapeHtml(t.mappings.filterAll)} (${allRows.length})</button>
            <button class="${this._mappingFilter === "active" ? "active" : ""}" data-map-filter="active">${escapeHtml(t.mappings.filterActive)} (${this._mappingsData?.active_count ?? 0})</button>
            <button class="${this._mappingFilter === "pending" ? "active" : ""}" data-map-filter="pending">${escapeHtml(t.mappings.filterPending)} (${this._mappingsData?.pending_count ?? 0})</button>
          </div>
        </div>
        <p class="hint">${escapeHtml(t.mappings.serviceHint)}</p>
        <div class="table-scroll">
          <table>
            <thead>
              <tr>
                <th>${escapeHtml(t.mappings.product)}</th>
                <th>${escapeHtml(t.mappings.merchant)}</th>
                <th>${escapeHtml(t.mappings.sku)}</th>
                <th>${escapeHtml(t.mappings.level)}</th>
                <th>${escapeHtml(t.mappings.confirmedBy)}</th>
                <th>${escapeHtml(t.mappings.status)}</th>
                <th>${escapeHtml(t.mappings.latestPrice)}</th>
                <th>${escapeHtml(t.mappings.action)}</th>
              </tr>
            </thead>
            <tbody>${bodyHtml}</tbody>
          </table>
        </div>
      </div>
    `;
  }

  _renderHealth() {
    const t = this._t();
    const merchants = this._healthData?.merchants || [];
    const summary = this._healthData?.summary || {};
    const audit = this._healthData?.audit_log || [];

    const cardsHtml =
      merchants.length === 0
        ? `<div class="card"><div class="empty">${escapeHtml(t.health.noHealth)}</div></div>`
        : merchants
            .map((m) => {
              const pct = Math.min(100, Math.round(Number(m.budget_used_pct || 0)));
              const circuitCls =
                m.circuit_state === "closed" ? "ok" : m.circuit_state === "half_open" ? "warn" : "bad";
              const canary = m.canary || {};
              const canaryStatus = canary.status || "unknown";
              const canaryCls =
                canaryStatus === "ok" ? "ok" : canaryStatus === "unknown" ? "muted" : "bad";
              const canaryLabel =
                canaryStatus === "ok"
                  ? t.health.canaryOk
                  : canaryStatus === "drift"
                  ? t.health.canaryDrift
                  : canaryStatus === "error"
                  ? t.health.canaryError
                  : t.health.canaryUnknown;

              return `
                <div class="card">
                  <div class="row-between">
                    <strong>${escapeHtml(m.name || m.merchant_id)}</strong>
                    <span class="badge ${circuitCls}">${escapeHtml(t.health.circuitState)}: ${escapeHtml(m.circuit_state)}</span>
                  </div>
                  <div class="budget-row">
                    <span>${escapeHtml(t.health.dailyBudget)}: <strong>${escapeHtml(m.daily_count)} / ${escapeHtml(m.daily_cap)}</strong> (${escapeHtml(m.daily_remaining)} ${escapeHtml(t.health.remaining)})</span>
                    <span>${pct}%</span>
                  </div>
                  <div class="progress"><div class="progress-fill" style="width:${pct}%"></div></div>
                  <div class="health-grid">
                    <div><span>${escapeHtml(t.health.failures)}</span><strong>${escapeHtml(m.consecutive_failures)}</strong></div>
                    <div><span>${escapeHtml(t.health.canary)}</span><strong class="badge ${canaryCls}">${escapeHtml(canaryLabel)}</strong></div>
                    <div><span>${escapeHtml(t.health.lastSuccess)}</span><strong>${escapeHtml(formatDateTime(m.last_success_at, this._lang))}</strong></div>
                    <div><span>${escapeHtml(t.health.lastFailure)}</span><strong>${escapeHtml(formatDateTime(m.last_failure_at, this._lang))}</strong></div>
                  </div>
                  ${canary.error ? `<div class="warn-line">${escapeHtml(canary.error)}</div>` : ""}
                  ${m.last_error ? `<div class="muted small">${escapeHtml(m.last_error)}</div>` : ""}
                </div>
              `;
            })
            .join("");

    const auditRows =
      audit.length === 0
        ? `<div class="empty">${escapeHtml(t.health.noAudit)}</div>`
        : audit
            .map(
              (a) => `
              <div class="audit-row">
                <span class="muted small">${escapeHtml(formatDateTime(a.ts, this._lang))}</span>
                <span class="pill">${escapeHtml(a.actor)}</span>
                <strong>${escapeHtml(a.action)}</strong>
                <span class="muted">${escapeHtml(a.detail_scrubbed)}</span>
              </div>
            `
            )
            .join("");

    return `
      <div class="card row-between wrap">
        <strong>${escapeHtml(t.health.title)}</strong>
        <span class="badge ${summary.in_refresh_window ? "ok" : "muted"}">
          ${escapeHtml(t.health.refreshWindow)}: ${escapeHtml(summary.in_refresh_window ? t.health.windowOpen : t.health.windowClosed)}
        </span>
      </div>
      <div class="health-cards">${cardsHtml}</div>
      <div class="card">
        <h3>${escapeHtml(t.health.auditTitle)}</h3>
        <div class="audit-list">${auditRows}</div>
      </div>
    `;
  }

  _render() {
    const t = this._t();
    let contentHtml = "";
    if (this._activeTab === "explorer") contentHtml = this._renderExplorer();
    else if (this._activeTab === "comparison") contentHtml = this._renderComparison();
    else if (this._activeTab === "quotes") contentHtml = this._renderQuotes();
    else if (this._activeTab === "mappings") contentHtml = this._renderMappings();
    else if (this._activeTab === "health") contentHtml = this._renderHealth();

    const tabsHtml = ["explorer", "comparison", "quotes", "mappings", "health"]
      .map(
        (tab) =>
          `<button class="tab ${this._activeTab === tab ? "active" : ""}" data-tab="${tab}">${escapeHtml(t.tabs[tab])}</button>`
      )
      .join("");

    this.shadowRoot.innerHTML = `
      <style>
        :host {
          display: block;
          min-height: 100vh;
          background: var(--primary-background-color, #111418);
          color: var(--primary-text-color, #e6edf3);
          font-family: var(--paper-font-body1_-_font-family, system-ui, -apple-system, sans-serif);
          box-sizing: border-box;
        }
        * { box-sizing: border-box; }
        .shell { max-width: 1240px; margin: 0 auto; padding: 16px 20px 40px; }
        header {
          display: flex; flex-wrap: wrap; gap: 12px; align-items: center; justify-content: space-between;
          margin-bottom: 16px; padding-bottom: 12px; border-bottom: 1px solid var(--divider-color, rgba(128,128,128,0.25));
        }
        .brand { display: flex; align-items: center; gap: 10px; }
        .brand h1 { margin: 0; font-size: 1.35rem; font-weight: 600; }
        .brand p { margin: 2px 0 0; font-size: 0.85rem; color: var(--secondary-text-color, #9aa5b1); }
        .header-actions { display: flex; gap: 8px; align-items: center; }
        button, select, input {
          font: inherit; color: inherit; background: var(--card-background-color, #1c2128);
          border: 1px solid var(--divider-color, rgba(128,128,128,0.35)); border-radius: 8px;
          padding: 7px 12px;
        }
        button { cursor: pointer; transition: background 0.15s, border-color 0.15s; }
        button:hover { border-color: var(--primary-color, #03a9f4); }
        .tabs { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 16px; }
        .tab.active, .segmented button.active {
          background: var(--primary-color, #03a9f4); color: #fff; border-color: var(--primary-color, #03a9f4); font-weight: 600;
        }
        .segmented { display: inline-flex; border-radius: 8px; overflow: hidden; border: 1px solid var(--divider-color, rgba(128,128,128,0.35)); }
        .segmented button { border: none; border-radius: 0; padding: 7px 12px; }
        .card {
          background: var(--card-background-color, #1c2128);
          border: 1px solid var(--divider-color, rgba(128,128,128,0.22));
          border-radius: var(--ha-card-border-radius, 12px);
          box-shadow: var(--ha-card-box-shadow, 0 2px 8px rgba(0,0,0,0.12));
          padding: 16px; margin-bottom: 16px;
        }
        .card h3 { margin: 0 0 12px; font-size: 1.05rem; }
        .toolbar { display: flex; flex-wrap: wrap; gap: 12px; align-items: flex-end; justify-content: space-between; margin-bottom: 12px; }
        .field { display: flex; flex-direction: column; gap: 6px; flex: 1 1 320px; }
        .field label { font-size: 0.82rem; color: var(--secondary-text-color, #9aa5b1); }
        .row-gap { display: flex; flex-wrap: wrap; gap: 8px; }
        .row-gap input { flex: 1 1 160px; }
        .row-gap select { flex: 2 1 240px; }
        .row-between { display: flex; justify-content: space-between; align-items: center; gap: 8px; }
        .wrap { flex-wrap: wrap; }
        .chart-meta { display: flex; flex-direction: column; gap: 8px; margin-bottom: 8px; }
        .hint { font-size: 0.8rem; color: var(--secondary-text-color, #9aa5b1); margin: 0 0 8px; }
        .legend { display: flex; flex-wrap: wrap; gap: 6px; }
        .legend-chip { display: inline-flex; align-items: center; gap: 6px; font-size: 0.82rem; padding: 4px 10px; border-radius: 999px; }
        .legend-chip.is-muted { opacity: 0.45; }
        .swatch { width: 10px; height: 10px; border-radius: 50%; display: inline-block; }
        .chart-wrap { position: relative; width: 100%; }
        .price-svg { width: 100%; height: auto; display: block; overflow: visible; }
        .grid-line { stroke: var(--divider-color, rgba(128,128,128,0.2)); stroke-width: 1; }
        .grid-line-v { stroke: var(--divider-color, rgba(128,128,128,0.1)); stroke-width: 1; }
        .axis-line { stroke: var(--secondary-text-color, #888); stroke-width: 1.2; }
        .axis-label { fill: var(--secondary-text-color, #9aa5b1); font-size: 11px; }
        .pt-hit { cursor: crosshair; }
        .tooltip {
          position: absolute; pointer-events: none; z-index: 10; min-width: 190px;
          background: var(--secondary-background-color, #252b33); color: var(--primary-text-color, #fff);
          border: 1px solid var(--divider-color, rgba(255,255,255,0.2)); border-radius: 8px;
          padding: 8px 10px; font-size: 0.8rem; box-shadow: 0 4px 14px rgba(0,0,0,0.3);
        }
        .stats-grid, .health-cards { display: grid; grid-template-columns: repeat(auto-fit, minmax(260px, 1fr)); gap: 12px; }
        .stat-card {
          background: var(--card-background-color, #1c2128);
          border: 1px solid var(--divider-color, rgba(128,128,128,0.22));
          border-radius: 10px; padding: 14px;
        }
        .stat-head { display: flex; justify-content: space-between; align-items: center; margin-bottom: 4px; }
        .stat-sub { font-size: 0.82rem; color: var(--secondary-text-color, #9aa5b1); margin-bottom: 10px; }
        .stat-grid, .health-grid, .quote-kpis { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 8px; }
        .quote-kpis { grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); margin: 12px 0; }
        .stat-grid div, .health-grid div, .quote-kpis div { display: flex; flex-direction: column; gap: 2px; }
        .stat-grid span, .health-grid span, .quote-kpis span { font-size: 0.75rem; color: var(--secondary-text-color, #9aa5b1); }
        .table-scroll { overflow-x: auto; }
        table { width: 100%; border-collapse: collapse; font-size: 0.88rem; }
        th, td { text-align: left; padding: 10px 8px; border-bottom: 1px solid var(--divider-color, rgba(128,128,128,0.2)); vertical-align: top; }
        th { font-size: 0.78rem; color: var(--secondary-text-color, #9aa5b1); text-transform: uppercase; letter-spacing: 0.03em; }
        .pill, .badge {
          display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 0.75rem;
          background: var(--secondary-background-color, rgba(128,128,128,0.18));
        }
        .badge.ok, .good { color: var(--success-color, #4caf50); }
        .badge.warn, .warn { color: var(--warning-color, #ff9800); }
        .badge.bad { color: var(--error-color, #ef5350); }
        .subcards { display: grid; grid-template-columns: repeat(auto-fit, minmax(220px, 1fr)); gap: 8px; }
        .subcard { padding: 10px; border-radius: 8px; background: var(--secondary-background-color, rgba(128,128,128,0.1)); }
        .budget-row { display: flex; justify-content: space-between; font-size: 0.85rem; margin: 10px 0 6px; }
        .progress { width: 100%; height: 8px; border-radius: 999px; background: var(--secondary-background-color, rgba(128,128,128,0.25)); overflow: hidden; margin-bottom: 12px; }
        .progress-fill { height: 100%; background: var(--primary-color, #03a9f4); }
        .audit-list { display: flex; flex-direction: column; gap: 6px; }
        .audit-row { display: flex; flex-wrap: wrap; gap: 8px; align-items: center; font-size: 0.82rem; padding: 6px 0; border-bottom: 1px solid var(--divider-color, rgba(128,128,128,0.12)); }
        .muted { color: var(--secondary-text-color, #9aa5b1); }
        .small { font-size: 0.78rem; }
        .empty { text-align: center; padding: 24px; color: var(--secondary-text-color, #9aa5b1); }
        .banner { padding: 10px 14px; border-radius: 8px; margin-bottom: 12px; font-size: 0.88rem; }
        .banner.error { background: rgba(239, 83, 80, 0.16); border: 1px solid var(--error-color, #ef5350); }
        .banner.info { background: rgba(3, 169, 244, 0.16); border: 1px solid var(--primary-color, #03a9f4); }
        .warn-line { margin-top: 8px; font-size: 0.82rem; color: var(--warning-color, #ff9800); }
        .btn-sm { padding: 4px 8px; font-size: 0.78rem; margin-right: 4px; }
        .actions { white-space: nowrap; }
      </style>
      <div class="shell">
        <header>
          <div class="brand">
            ${this._narrow ? `<button id="menu-btn" aria-label="Menu">☰</button>` : ""}
            <div>
              <h1>${escapeHtml(t.title)}</h1>
              <p>${escapeHtml(t.subtitle)}</p>
            </div>
          </div>
          <div class="header-actions">
            <div class="segmented" role="group" aria-label="Language">
              <button class="${this._lang === "en" ? "active" : ""}" data-lang="en">EN</button>
              <button class="${this._lang === "es-CO" ? "active" : ""}" data-lang="es-CO">ES-CO</button>
            </div>
            <button id="refresh-btn">${escapeHtml(this._loading ? t.loading : t.refresh)}</button>
          </div>
        </header>

        ${this._error ? `<div class="banner error">${escapeHtml(this._error)}</div>` : ""}
        ${this._toast ? `<div class="banner info">${escapeHtml(this._toast)}</div>` : ""}

        <nav class="tabs">${tabsHtml}</nav>
        <main>${contentHtml}</main>
      </div>
    `;

    this._bindEvents();
  }

  _bindEvents() {
    const root = this.shadowRoot;
    root.getElementById("menu-btn")?.addEventListener("click", () => this._toggleMenu());
    root.getElementById("refresh-btn")?.addEventListener("click", () => this._loadAll());

    root.querySelectorAll("[data-lang]").forEach((btn) => {
      btn.addEventListener("click", () => {
        this._lang = btn.getAttribute("data-lang") || "en";
        this._render();
      });
    });

    root.querySelectorAll("[data-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        this._activeTab = btn.getAttribute("data-tab") || "explorer";
        this._toast = null;
        this._render();
      });
    });

    root.querySelectorAll("[data-metric]").forEach((btn) => {
      btn.addEventListener("click", () => {
        this._metricMode = btn.getAttribute("data-metric") || "price";
        this._render();
      });
    });

    root.querySelectorAll("[data-toggle-series]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const sid = String(btn.getAttribute("data-toggle-series"));
        if (this._hiddenSeries.has(sid)) this._hiddenSeries.delete(sid);
        else this._hiddenSeries.add(sid);
        this._render();
      });
    });

    root.querySelectorAll("[data-map-filter]").forEach((btn) => {
      btn.addEventListener("click", () => {
        this._mappingFilter = btn.getAttribute("data-map-filter") || "all";
        this._render();
      });
    });

    root.querySelectorAll("[data-resolve-map]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const [gid, mid, sid, decision] = (btn.getAttribute("data-resolve-map") || "").split(":");
        this._callResolveMapping(Number(gid), mid, Number(sid), decision);
      });
    });

    const filterInput = root.getElementById("product-filter");
    filterInput?.addEventListener("input", (ev) => {
      this._productFilter = ev.target.value || "";
      this._render();
      const restored = this.shadowRoot.getElementById("product-filter");
      if (restored) {
        restored.focus();
        restored.setSelectionRange(this._productFilter.length, this._productFilter.length);
      }
    });

    const productSelect = root.getElementById("product-select");
    productSelect?.addEventListener("change", (ev) => {
      this._selectProduct(ev.target.value);
    });

    const tooltip = root.getElementById("chart-tooltip");
    const chartWrap = root.querySelector(".chart-wrap");
    if (tooltip && chartWrap && Array.isArray(this._plottedPoints)) {
      root.querySelectorAll(".pt-hit").forEach((el) => {
        el.addEventListener("mouseenter", (ev) => {
          const idx = Number(el.getAttribute("data-pt-idx"));
          const info = this._plottedPoints[idx];
          if (!info) return;
          const t = this._t();
          const pt = info.pt;
          const unitTxt = pt.unit_price_norm
            ? `${formatCop(pt.unit_price_norm)} / ${pt.norm_unit || "unit"}`
            : "—";
          tooltip.innerHTML = `
            <div><strong>${escapeHtml(info.merchant)}</strong> · ${escapeHtml(formatDateTime(pt.ts, this._lang))}</div>
            <div class="small muted">${escapeHtml(info.skuName)}</div>
            <div>${escapeHtml(t.comparison.price)}: <strong>${escapeHtml(pt.price_formatted || formatCop(pt.price))}</strong></div>
            <div>${escapeHtml(t.comparison.unitPrice)}: <strong>${escapeHtml(unitTxt)}</strong></div>
            ${pt.promo ? `<div class="warn">${escapeHtml(t.explorer.promoMarker)}${pt.list_price ? ` (${escapeHtml(formatCop(pt.list_price))})` : ""}</div>` : ""}
            ${info.isGap ? `<div class="bad">${escapeHtml(t.explorer.gapMarker)}</div>` : ""}
          `;
          const rect = chartWrap.getBoundingClientRect();
          const x = Math.min(rect.width - 210, Math.max(8, ev.clientX - rect.left + 12));
          const y = Math.max(8, ev.clientY - rect.top - 16);
          tooltip.style.left = `${x}px`;
          tooltip.style.top = `${y}px`;
          tooltip.style.display = "block";
        });
        el.addEventListener("mouseleave", () => {
          tooltip.style.display = "none";
        });
      });
    }
  }
}

if (!customElements.get("grocery-hub-panel")) {
  customElements.define("grocery-hub-panel", GroceryHubPanel);
}
export default GroceryHubPanel;
