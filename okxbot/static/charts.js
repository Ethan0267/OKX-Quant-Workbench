"use strict";

(() => {
  const dates = new Intl.DateTimeFormat("zh-CN", {
    timeZone: "Asia/Shanghai", month: "2-digit", day: "2-digit",
  });
  const tickFormat = new Intl.NumberFormat("en-US", { maximumFractionDigits: 6 });
  const returnFormat = new Intl.NumberFormat("en-US", { maximumFractionDigits: 3 });
  const palette = {
    grid: "#29354d", axis: "#9eacc8", up: "#53d7aa", down: "#fb859e",
    active: "#b6b6ff", line: "#a6a7ff", cross: "#70799c",
  };

  function canvasContext(canvas) {
    const { width, height } = canvas.getBoundingClientRect();
    if (width < 1 || height < 1) return null;
    const ratio = Math.min(window.devicePixelRatio || 1, 3);
    const pixelWidth = Math.round(width * ratio);
    const pixelHeight = Math.round(height * ratio);
    if (canvas.width !== pixelWidth) canvas.width = pixelWidth;
    if (canvas.height !== pixelHeight) canvas.height = pixelHeight;
    const ctx = canvas.getContext("2d");
    ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
    ctx.clearRect(0, 0, width, height);
    return { ctx, width, height };
  }

  function bounds(values) {
    let low = Infinity;
    let high = -Infinity;
    for (const value of values) {
      low = Math.min(low, value);
      high = Math.max(high, value);
    }
    const padding = (high - low || Math.abs(high) * 0.025 || 1) * 0.09;
    return [low - padding, high + padding];
  }

  function axes(ctx, width, height, rows, domain, plot, minimal, formatter = tickFormat) {
    const [low, high] = domain;
    ctx.font = '10px "SF Mono", Menlo, monospace';
    ctx.textBaseline = "middle";
    ctx.lineWidth = 1;
    const steps = minimal ? 3 : 5;
    for (let tick = 0; tick <= steps; tick += 1) {
      const y = plot.top + plot.height * tick / steps;
      ctx.strokeStyle = palette.grid;
      ctx.beginPath();
      ctx.moveTo(plot.left, y);
      ctx.lineTo(plot.right, y);
      ctx.stroke();
      ctx.fillStyle = palette.axis;
      ctx.textAlign = "right";
      ctx.fillText(formatter.format(high - (high - low) * tick / steps), width - 2, y);
    }
    const labelCount = Math.min(width < 390 ? 3 : 6, rows.length);
    for (let tick = 0; tick < labelCount; tick += 1) {
      const index = Math.round((rows.length - 1) * tick / Math.max(1, labelCount - 1));
      ctx.fillStyle = palette.axis;
      ctx.textAlign = tick === 0 ? "left" : tick === labelCount - 1 ? "right" : "center";
      const value = new Date(rows[index][0]);
      const label = dates.format(value);
      ctx.fillText(label, plot.left + plot.width * tick / Math.max(1, labelCount - 1), height - 9);
    }
  }

  function layout(width, height, domain) {
    const gutter = Math.max(62, Math.max(...domain.map((n) => tickFormat.format(n).length)) * 7 + 8);
    const widthInside = Math.max(10, width - gutter - 3);
    return { left: 3, right: 3 + widthInside, width: widthInside, top: 10, height: height - 35 };
  }

  class Candles {
    constructor(canvas, rows, fills, options = {}) {
      this.canvas = canvas;
      this.rows = rows;
      this.fills = new Map();
      fills.forEach((fill, index) => {
        if (!this.fills.has(fill.ts)) this.fills.set(fill.ts, []);
        this.fills.get(fill.ts).push({ fill, index });
      });
      this.options = options;
      this.defaultCount = Math.min(112, rows.length);
      this.count = this.defaultCount;
      this.start = rows.length - this.count;
      this.selected = null;
      this.selectedFill = null;
      this.hover = null;
      this.active = null;
      if (!options.minimal) {
        canvas.addEventListener("pointermove", (event) => {
          const index = this.indexAt(event);
          if (this.hover !== index) {
            this.hover = index;
            this.paint();
          }
        });
        canvas.addEventListener("pointerleave", () => {
          this.hover = null;
          this.paint();
        });
        canvas.addEventListener("click", (event) => {
          const row = rows[this.indexAt(event)];
          const markers = row && this.fills.get(row[0]);
          if (markers?.length) {
            const current = markers.findIndex(({ index }) => index === this.selectedFill);
            this.options.onFill(markers[(current + 1) % markers.length].index, false);
          }
        });
      }
      this.resize = new ResizeObserver(() => this.paint());
      this.resize.observe(canvas);
      this.paint();
    }

    indexAt(event) {
      if (!this.active) return null;
      const offset = event.clientX - this.canvas.getBoundingClientRect().left - this.active.left;
      if (offset < 0 || offset >= this.active.width) return null;
      return this.start + Math.min(this.count - 1, Math.floor(offset / this.active.width * this.count));
    }

    select(timestamp, fillIndex = null) {
      const index = this.rows.findIndex((row) => row[0] === timestamp);
      if (index < 0) return;
      this.selected = index;
      this.selectedFill = fillIndex;
      this.hover = null;
      if (this.count > this.defaultCount || index < this.start || index >= this.start + this.count) {
        this.count = this.defaultCount;
        this.start = Math.max(0, Math.min(this.rows.length - this.count, index - Math.floor(this.count / 2)));
      }
      this.paint();
    }

    shift(direction) {
      if (this.count === this.rows.length) this.count = this.defaultCount;
      this.start = Math.max(0, Math.min(this.rows.length - this.count, this.start + direction * Math.ceil(this.count * 0.75)));
      this.hover = null;
      this.paint();
    }

    all() {
      this.count = this.rows.length;
      this.start = 0;
      this.hover = null;
      this.paint();
    }

    paint() {
      const context = canvasContext(this.canvas);
      if (!context || !this.rows.length) return;
      const { ctx, width, height } = context;
      const rows = this.rows.slice(this.start, this.start + this.count);
      const domain = bounds(rows.flatMap((row) => [row[2], row[3]]));
      const [low, high] = domain;
      const plot = layout(width, height, domain);
      this.active = plot;
      axes(ctx, width, height, rows, domain, plot, this.options.minimal);
      const space = plot.width / rows.length;
      const bodyWidth = Math.min(10, Math.max(0.55, space * 0.62));
      const y = (value) => plot.top + (high - value) / (high - low) * plot.height;

      rows.forEach((row, index) => {
        const [ts, open, top, bottom, close] = row;
        const x = plot.left + (index + 0.5) * space;
        const globalIndex = this.start + index;
        if (globalIndex === this.selected || globalIndex === this.hover) {
          ctx.fillStyle = globalIndex === this.selected ? "#a6a7ff23" : "#c3c9ff14";
          ctx.fillRect(x - space / 2, plot.top, space, plot.height);
          ctx.strokeStyle = globalIndex === this.selected ? palette.active : palette.cross;
          ctx.setLineDash([4, 4]);
          ctx.beginPath();
          ctx.moveTo(x, plot.top);
          ctx.lineTo(x, plot.top + plot.height);
          ctx.stroke();
          ctx.setLineDash([]);
        }
        const color = close >= open ? palette.up : palette.down;
        ctx.strokeStyle = color;
        ctx.fillStyle = color;
        ctx.beginPath();
        ctx.moveTo(x, y(top));
        ctx.lineTo(x, y(bottom));
        ctx.stroke();
        ctx.fillRect(x - bodyWidth / 2, Math.min(y(open), y(close)), bodyWidth, Math.max(1, Math.abs(y(close) - y(open))));
        const items = this.fills.get(ts) || [];
        for (const side of ["buy", "sell"]) {
          const sideItems = items.filter(item => item.fill.side === side);
          if (!sideItems.length) continue;
          const buy = side === "buy";
          const markY = buy ? Math.min(plot.top + plot.height - 3, y(bottom) + 9) : Math.max(plot.top + 3, y(top) - 9);
          ctx.fillStyle = buy ? palette.up : palette.down;
          ctx.strokeStyle = "#0e1727";
          const radius = globalIndex === this.selected ? 7 : 4.5;
          const vertical = buy ? -radius : radius;
          ctx.beginPath();
          ctx.moveTo(x, markY + vertical);
          ctx.lineTo(x + radius, markY - vertical);
          ctx.lineTo(x - radius, markY - vertical);
          ctx.closePath();
          ctx.fill();
          ctx.stroke();
          if (sideItems.length > 1) {
            const countY = buy ? markY - 10 : markY + 10;
            ctx.textAlign = "center";
            ctx.fillText(String(sideItems.length), x, countY);
          }
        }
      });
      const focus = this.hover ?? this.selected ?? (this.start + rows.length - 1);
      if (this.options.onMeta) this.options.onMeta(this.rows[focus], rows[0][0], rows[rows.length - 1][0]);
    }

    destroy() {
      this.resize.disconnect();
    }
  }

  class Equity {
    constructor(canvas, rows, comparison = []) {
      this.canvas = canvas;
      this.rows = rows;
      this.comparison = comparison;
      this.resize = new ResizeObserver(() => this.paint());
      this.resize.observe(canvas);
      this.paint();
    }

    paint() {
      const context = canvasContext(this.canvas);
      if (!context || !this.rows.length) return;
      const { ctx, width, height } = context;
      const domain = bounds([...this.rows, ...this.comparison].map((row) => row[1]));
      const plot = layout(width, height, domain);
      axes(ctx, width, height, this.rows, domain, plot, true, this.comparison.length ? returnFormat : tickFormat);
      const [low, high] = domain;
      const x = (i) => plot.left + plot.width * i / Math.max(1, this.rows.length - 1);
      const y = (value) => plot.top + (high - value) / (high - low) * plot.height;
      const bottom = plot.top + plot.height;
      const trace = (rows) => rows.forEach((row, i) => {
        if (i === 0) ctx.moveTo(x(i), y(row[1]));
        else ctx.lineTo(x(i), y(row[1]));
      });
      if (!this.comparison.length) {
        ctx.beginPath();
        trace(this.rows);
        ctx.lineTo(x(this.rows.length - 1), bottom);
        ctx.lineTo(plot.left, bottom);
        ctx.closePath();
        const gradient = ctx.createLinearGradient(0, plot.top, 0, bottom);
        gradient.addColorStop(0, "#a6a7ff50");
        gradient.addColorStop(1, "#a6a7ff03");
        ctx.fillStyle = gradient;
        ctx.fill();
      }
      for (const [rows, color] of [[this.rows, palette.line], [this.comparison, "#53d7aa"]]) {
        if (!rows.length) continue;
        ctx.beginPath();
        trace(rows);
        ctx.strokeStyle = color;
        ctx.lineWidth = 1.7;
        ctx.stroke();
      }
    }

    destroy() {
      this.resize.disconnect();
    }
  }

  window.WorkbenchCharts = { Candles, Equity };
})();
