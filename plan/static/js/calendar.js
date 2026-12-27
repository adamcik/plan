/* This file is part of the plan timetable generator, see LICENSE for details. */

(function () {
  const zigZagDecode = (i) => (i >> 1) ^ -(i & 1);

  class DeltaDeltaDecoder {
    constructor() {
      this.prev = null;
      this.prev_delta = 0;
    }
    decode(value) {
      if (this.prev === null) {
        this.prev = value;
        return value;
      }
      this.prev_delta += value;
      this.prev += this.prev_delta;
      return this.prev;
    }
  }

  window.drawCalendar = (container, content, styleNonce = null) => {
    // FIXME: Consider show active dates for new semesters?
    Promise.resolve(content)
      .then((content) => {
        const data = [];

        const daysDecoder = new DeltaDeltaDecoder();
        const countsDecoder = new DeltaDeltaDecoder();

        content.split(",").forEach((v) => {
          v = v.split(":");
          v = v.length == 1 ? [0, v[0]] : v;
          v = v.map((i) => zigZagDecode(Number(i)));
          data.push({
            date: new Date(8.64e7 * daysDecoder.decode(v[0])),
            value: countsDecoder.decode(v[1]),
          });
        });
        return data;
      })
      .then((data) => {
        const iso_year = (d) => Number(d3.utcFormat("%G")(d));
        const iso_week = (d) => Number(d3.utcFormat("%V")(d));
        const iso_dow = (d) => Number(d3.utcFormat("%u")(d));

        const width = 920;
        const marginLeft = 40;
        const marginRight = 0;
        const marginTop = 0;
        const marginBottom = 0;
        // Reserve one cell-height row for month labels above each year's seven days.
        const weekdays = [-1, 1, 2, 3, 4, 5, 6, 7];
        const colorDomain = d3.extent(data, (d) => d.value);

        function calendar({ date = Plot.identity, inset = 0.5, ...options } = {}) {
          let D;
          return {
            fy: {
              transform: (data) => (D = Plot.valueof(data, date, Array)).map((d) => iso_year(d)),
            },
            x: {
              transform: () => D.map((d) => iso_week(d) - 1),
            },
            y: { transform: () => D.map((d) => iso_dow(d)) },
            inset,
            ...options,
          };
        }

        class MonthLine extends Plot.Mark {
          static defaults = { stroke: "currentColor", strokeWidth: 1 };
          constructor(data, options = {}) {
            const { x, y } = options;
            super(
              data,
              { x: { value: x, scale: "x" }, y: { value: y, scale: "y" } },
              options,
              MonthLine.defaults,
            );
          }
          render(index, { x, y }, { x: X, y: Y }, dimensions) {
            const { marginTop, marginBottom, height } = dimensions;
            const dx = x.bandwidth(),
              dy = y.bandwidth();
            return htl.svg`<path fill=none stroke=${this.stroke} stroke-width=${this.strokeWidth} d=${Array.from(
              index,
              (i) =>
                `${
                  Y[i] > marginTop + dy * 1.5 // is the first day a Monday?
                    ? `M${X[i] + dx},${marginTop + dy}V${Y[i]}h${-dx}`
                    : `M${X[i]},${marginTop + dy}`
                }V${height - marginBottom}`,
            ).join("")}>`;
          }
        }

        // Each ISO year needs its own week scale, but all years share a color scale.
        return d3
          .groups(data, (d) => iso_year(d.date))
          .sort(([a], [b]) => d3.descending(a, b))
          .map(([year, data]) => {
            const start = d3.utcDay.offset(d3.min(data, (d) => d.date));
            const end = d3.utcDay.offset(d3.max(data, (d) => d.date));
            // December 28 is always in the final ISO week of its year.
            const weeks = d3.range(iso_week(new Date(Date.UTC(year, 11, 28))));
            const cellSize = (width - marginLeft - marginRight) / weeks.length;

            return Plot.plot({
              padding: 0,
              width,
              height: marginTop + marginBottom + weekdays.length * cellSize,
              marginLeft,
              marginRight,
              marginTop,
              marginBottom,
              x: {
                axis: null,
                domain: weeks,
                round: false,
              },
              y: {
                axis: "left",
                tickFormat: Plot.formatWeekday("en"),
                tickSize: 0,
                domain: weekdays,
                ticks: [1, 2, 3, 4, 5, 6, 7],
                round: false,
              },
              fy: {
                domain: [year],
                tickFormat: "",
                reverse: true,
                padding: 0,
                round: false,
              },
              color: {
                domain: colorDomain,
                // FIXME: Tweak scale
                scheme: "Greens",
                type: "pow",
                exponent: 1 / 5,
              },
              marks: [
                Plot.cell(
                  data,
                  calendar({
                    date: "date",
                    fill: (d) => d.value,
                    title: (d) => `${d3.utcFormat("%Y-%m-%d")(d.date)}\n${d.value} new timetables`,
                  }),
                ),
                new MonthLine(
                  d3.utcMonths(d3.utcMonth(start), end),
                  calendar({ stroke: "white", strokeWidth: 3 }),
                ),
                Plot.text(
                  d3.utcMonths(d3.utcMonth(start), end).map(d3.utcThursday.ceil),
                  calendar({
                    text: d3.utcFormat("%b"),
                    frameAnchor: "left",
                    y: -1,
                    dx: -5,
                  }),
                ),
                Plot.text(
                  // Group by last sunday of the month, i.e. get next month and go one day back, then find sunday.
                  [
                    ...d3.rollup(
                      data,
                      (v) => d3.sum(v, (d) => d.value),
                      (d) => d3.utcThursday.floor(d3.utcDay.offset(d3.utcMonth.ceil(d.date), -1)),
                    ),
                  ].map(([date, value]) => ({ date, value })),
                  calendar({
                    date: "date",
                    text: (d) => d.value,
                    frameAnchor: "right",
                    y: -1,
                    dx: 5,
                  }),
                ),
                //Plot.text(
                //  d3.utcDays(start, end),
                //  calendar({ text: d3.utcFormat("%-d") }),
                //),
              ],
            });
          });
      })
      .then((plots) => {
        for (const plot of plots) {
          if (styleNonce) {
            plot.querySelectorAll("style").forEach((node) => {
              node.setAttribute("nonce", styleNonce);
            });
          }
          container.appendChild(plot);
        }
      });
  };
})();
