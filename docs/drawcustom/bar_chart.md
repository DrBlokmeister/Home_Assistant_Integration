# Bar charts for drawcustom

The fork adds `type: bar_chart` (also `barchart`) to `open_epaper_link.drawcustom` in 4.0.4.3b1. It draws one equally spaced bar per list item in the supplied order. No recorder data, custom font or chart macro is required.

## Today's electricity prices

Choose your tag as the target and replace the example sensor with the entity that has the `raw_today` attribute. This action reads the list directly so native datetimes keep their time zone. Leave `dry-run` enabled to inspect the image entity first. Changing it to `false` sends the drawing.

```yaml
action: open_epaper_link.drawcustom
target:
  device_id: "<tag device ID>"
data:
  dry-run: true
  payload:
    - type: bar_chart
      entity_id: sensor.example_prices
      attribute: raw_today
      highlight: now
      summary: true
      prefix: "€"
```

The same action fits hourly and quarter-hourly lists. These previews use synthetic prices.

| 24 hourly slots, 296 × 128 | 96 quarter-hour slots, 384 × 168 |
| --- | --- |
| ![Hourly prices with a negative midday dip and the 18:00 slot highlighted](price-24.png) | ![Quarter-hour prices with a negative midday dip and the 18:15 slot highlighted](price-96.png) |

Each timed record must have `start`, `end` and `value`. Times can be timezone-aware datetimes or ISO strings with offsets. The chart uses the Home Assistant time zone for labels and compares absolute instants for the highlight, including repeated hours. It includes the start and excludes the end. Use `raw_tomorrow` for the next day. If no interval contains the current time, no bar is selected. Schedule the action at price changes to refresh the image. A chart shows a snapshot of the data at draw time.

The prefix labels the supplied prices. It does not convert currency or units. Prices auto-scale around zero. For a fixed range add `y_min: -0.10` and `y_max: 0.50`. Bars outside the range are clipped and the summary retains the actual prices.

## Supply your own values

Replace the chart element in the example with one of these. With Y values alone, labels start at zero. Set `interval_minutes` to label time slots and `start_hour` to choose their starting hour.

```yaml
- type: bar_chart
  data: [0.21, 0.18, -0.02, 0.11, 0.25, 0.31]
  interval_minutes: 60
  start_hour: 12
  highlight: 2
  prefix: "€"
  summary: true
```

X/Y pairs and maps use category labels. X values are neither sorted nor interpreted as distances. Repeated labels have their own slots.

```yaml
- type: bar_chart
  data:
    - ["Mon", 12]
    - ["Tue", 8]
    - {x: "Wed", y: 17}
    - ["Thu", null]
    - ["Fri", 13]
  highlight: 2
```

Templates that return a list also work. For a sensor with values but no usable timestamps, this example creates a noon-to-noon plot from two ordinary 96-slot days. Run it only when both lists are complete. For daylight-saving transitions, prefer timed records.

```yaml
- type: bar_chart
  data: >-
    {% set today = state_attr('sensor.example_prices', 'today') or [] %}
    {% set tomorrow = state_attr('sensor.example_prices', 'tomorrow') or [] %}
    {{ today[48:] + tomorrow[:48] if today | length == 96 and tomorrow | length == 96 else [] }}
  interval_minutes: 15
  start_hour: 12
  prefix: "€"
  summary: true
```

## Options

| Field | Behavior |
| --- | --- |
| `data` | List or JSON array of numeric Y values, X/Y pairs, X/Y maps or timed records. Numeric strings work. A null Y keeps an empty slot. |
| `entity_id`, `attribute` | Use both in place of `data` to read a list directly. The caller needs read access. |
| `highlight` | Optional zero-based index or `now` for timed records. Selection also draws a small marker under the plot when axes are on. |
| `interval_minutes`, `start_hour` | Optional clock labels for plain values. The first slot starts at midnight by default. |
| `x`, `y`, `width`, `height` | Pixel bounds within the action's rotated layout. Defaults to the remaining canvas from the top left. Leave space for a title or a date by increasing `y`. |
| `y_min`, `y_max` | Optional numeric limits. The range must include zero. |
| `summary`, `axes` | The summary is off by default. It shows the minimum and maximum, plus the highlighted slot and value when present. Axes and grid are on by default. |
| `prefix`, `decimals` | Optional label prefix and decimal places (0–10). The default precision follows the scale, with at least two decimals when a prefix is present. |
| `fill`, `highlight_color` | Bar and selection colors. Defaults are `black` and the panel's `accent`. |
| `gap` | Space after each bar in pixels. Defaults to one pixel when at least three pixels per slot are available, otherwise zero. |
| `visible` | Uses the same visibility rule as the other drawcustom elements. |

Labels thin out as space gets tight. Bars never merge. Empty or entirely missing series, invalid numbers, overlapping current intervals and charts too large for the available pixels raise an action error before any target gets an upload. Use `axes: false` for a compact sparkline-style chart. Other payload elements can be painted before and after the chart.
