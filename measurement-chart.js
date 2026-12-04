// Display an archived VNA acquisition without interpolating across unsupported antenna ranges.
function measurementChart(container, caption, legend, compact = false) {
  const ns = "http://www.w3.org/2000/svg";
  let current = null,
    lastWidth = 0;
  function element(tag, attributes, text) {
    const node = document.createElementNS(ns, tag);
    for (const [key, value] of Object.entries(attributes))
      node.setAttribute(key, value);
    if (text !== undefined) node.textContent = text;
    return node;
  }
  function clear(message) {
    current = null;
    container.replaceChildren();
    if (legend) legend.hidden = true;
    caption.textContent = message;
  }
  function render() {
    if (!current || !container.clientWidth) return;
    const { data, route } = current;
    const latest = data.readings,
      previous = data.previous.flat();
    const spot = latest.length === 1;
    const width = (lastWidth = Math.max(220, container.clientWidth));
    const left = 44,
      right = width - 12,
      top = 24,
      bottom = compact ? 79 : 175;
    const svg = element("svg", {
      viewBox: "0 0 " + width + " " + (bottom + 49),
      role: "img",
      "aria-label": spot
        ? "SWR history at " + latest[0].f / 1000 + " kHz"
        : "SWR by frequency",
    });
    const plotText = (x, y, label, anchor = "start") =>
      svg.append(element("text", { x, y, "text-anchor": anchor }, label));
    const xValue = spot ? (p) => Date.parse(p.ts) : (p) => p.f;
    const latestX = xValue(latest[0]),
      lastX = xValue(latest.at(-1));
    let xMin = latestX,
      xMax = lastX;
    let yMin = Infinity,
      yMax = -Infinity;
    for (const p of latest) {
      yMin = Math.min(yMin, p.SWR * 0.8);
      yMax = Math.max(yMax, p.SWR * 1.2);
    }
    for (const p of previous) {
      xMin = Math.min(xMin, xValue(p));
      xMax = Math.max(xMax, xValue(p));
      yMin = Math.min(yMin, p.SWR);
      yMax = Math.max(yMax, p.SWR);
    }
    const pad = (yMax - yMin) * 0.08;
    yMin = Math.max(0, yMin - pad);
    yMax += pad;
    const x = (value) =>
      xMin === xMax
        ? (left + right) / 2
        : left + ((value - xMin) / (xMax - xMin)) * (right - left);
    const y = (value) =>
      bottom - ((value - yMin) / (yMax - yMin)) * (bottom - top);
    plotText(left, 14, "SWR");
    for (let i = 0; i <= 4; i += compact ? 2 : 1) {
      const value = yMin + ((yMax - yMin) * i) / 4,
        py = y(value);
      svg.append(
        element("line", {
          x1: left,
          x2: right,
          y1: py,
          y2: py,
          stroke: "var(--rule)",
        }),
      );
      plotText(
        left - 6,
        py + 4,
        value.toFixed(yMax > 100 ? 0 : yMax > 10 ? 1 : 2),
        "end",
      );
    }
    const sameDay =
      spot &&
      new Date(xMin).toISOString().slice(0, 10) ===
        new Date(xMax).toISOString().slice(0, 10);
    const tickText = (value) => {
      if (!spot) return Number((value / 1e6).toFixed(4)).toString();
      const iso = new Date(value).toISOString();
      return sameDay
        ? iso.slice(11, xMax - xMin < 60000 ? 19 : 16)
        : iso.slice(0, 10);
    };
    const tickCount =
      xMin === xMax ? 1 : spot && !sameDay ? 2 : width < 420 ? 3 : 5;
    for (let i = 0; i < tickCount; i++) {
      const value = xMin + ((xMax - xMin) * i) / Math.max(1, tickCount - 1);
      plotText(
        x(value),
        bottom + 18,
        tickText(value),
        tickCount === 1
          ? "middle"
          : i === 0
            ? "start"
            : i === tickCount - 1
              ? "end"
              : "middle",
      );
    }
    const axisLabel = spot
      ? latest[0].f / 1000 +
        " kHz · " +
        (sameDay ? new Date(xMin).toISOString().slice(0, 10) + " · " : "") +
        "UTC"
      : "Frequency (MHz)";
    plotText((left + right) / 2, bottom + 40, axisLabel, "middle");
    const brand = "var(--brand)";
    function marker(parent, p, old) {
      const dot = element("circle", {
        cx: x(xValue(p)),
        cy: y(p.SWR),
        r: old ? 2.5 : 3.5,
        fill: old ? "var(--scatter)" : brand,
        opacity: old ? 0.75 : 1,
      });
      if (!compact)
        dot.append(
          element(
            "title",
            {},
            (old ? "Previous" : "Latest") +
              " · " +
              p.ts +
              " · " +
              p.f / 1000 +
              " kHz · SWR " +
              p.SWR.toFixed(3),
          ),
        );
      parent.append(dot);
    }
    if (spot) {
      const swr = latest[0].SWR;
      svg.append(
        element("rect", {
          x: left,
          y: y(swr * 1.2),
          width: right - left,
          height: y(swr * 0.8) - y(swr * 1.2),
          fill: brand,
          opacity: 0.14,
        }),
        element("line", {
          x1: left,
          x2: right,
          y1: y(swr),
          y2: y(swr),
          stroke: brand,
          "stroke-width": 2,
        }),
      );
    } else {
      for (const [lo, hi] of route.windows) {
        const part = latest.filter((p) => p.f >= lo && p.f <= hi);
        if (!part.length) continue;
        const coords = (rows, factor) =>
          rows.map((p) => x(p.f) + "," + y(p.SWR * factor)).join(" ");
        svg.append(
          element("polygon", {
            points: coords(part, 1.2) + " " + coords([...part].reverse(), 0.8),
            fill: brand,
            opacity: 0.14,
          }),
          element("polyline", {
            points: coords(part, 1),
            fill: "none",
            stroke: brand,
            "stroke-linejoin": "round",
            "stroke-width": 2.5,
          }),
        );
        if (part.length === 1) marker(svg, part[0], false);
      }
    }
    const scatter = element("g", { "aria-label": "Previous measurements" });
    const occupied = new Set();
    for (const p of previous) {
      if (compact) {
        const pixel = Math.round(x(xValue(p))) + "," + Math.round(y(p.SWR));
        if (occupied.has(pixel)) continue;
        occupied.add(pixel);
      }
      marker(scatter, p, true);
    }
    svg.append(scatter);
    if (spot) marker(svg, latest[0], false);
    container.replaceChildren(svg);
  }
  const observer = new ResizeObserver(() => {
    if (current && container.clientWidth && container.clientWidth !== lastWidth)
      render();
  });
  observer.observe(container);
  function draw(data, route) {
    if (!data.readings.length) {
      clear("No measurements recorded on this route.");
      return;
    }
    current = { data, route };
    const count = data.previous.length,
      points = data.readings.length;
    if (legend) legend.hidden = false;
    const stamp = data.ts.replace("T", " ").replace("Z", " UTC");
    caption.textContent = compact
      ? "Last measured " + stamp
      : data.kind +
        " · " +
        stamp +
        " · " +
        points +
        (points === 1 ? " point" : " points") +
        " · " +
        (count
          ? count + " earlier comparable measurement" + (count === 1 ? "" : "s")
          : "No earlier comparable measurement");
    render();
  }
  return { draw, clear, destroy: () => observer.disconnect() };
}
