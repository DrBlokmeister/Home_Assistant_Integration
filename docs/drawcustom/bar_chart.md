# Drawing charts from values

Use `type: chart` in a `drawcustom` payload. Supply your own values directly or with a Home Assistant template. Each chart draws one series. It needs no recorder history or sensor-specific configuration.

## Start with Y values

Choose a tag and run this action to preview the chart on its image entity. Keep `dry-run: true` while checking your layout. Setting it to `false` sends the drawing.

```yaml
action: open_epaper_link.drawcustom
target:
  device_id: "<tag device ID>"
data:
  dry-run: true
  payload:
    - type: chart
      data: [8, 13, 6, 16, 11, 4, 9]
      labels: [Mon, Tue, Wed, Thu, Fri, Sat, Sun]
      highlight: 3
```

![Orders by weekday, with Thursday highlighted](chart-orders.png)

The previews use synthetic data and a separate title element. To reproduce a title, place a `text` element at `x: 2`, `y: 2`, `size: 14` before the chart and give the chart `y: 21`.

## Line with irregular X spacing

Replace the chart element with the following to draw a cooling test. Minutes 0 and 1 sit much closer than minutes 20 and 30. A line can have a Y range that excludes zero.

```yaml
- type: chart
  kind: line
  data:
    x: [0, 1, 3, 7, 12, 20, 30]
    y: [83, 74, 63, 51, 43, 36, 32]
  y_min: 25
  y_max: 85
  highlight: 3
```

![Temperature at irregular measurement times](chart-cooling.png)

The two lists can come from independent Jinja expressions. These three inputs describe the same series when `minutes` is `[0, 1, 5]` and `measurements` is `[12, 15, 11]`.

```yaml
data:
  x: "{{ minutes }}"
  y: "{{ measurements }}"
```

```yaml
data: [[0, 12], [1, 15], [5, 11]]
```

```yaml
data: [{x: 0, y: 12}, {x: 1, y: 15}, {x: 5, y: 11}]
```

## Place bars on a numeric X axis

Bar charts default to equally spaced categories, even when their labels are numbers. Use `x_scale: linear` for actual X coordinates. Here each bar spans one kilometre and is centered on the measured distance. Negative changes extend downward.

```yaml
- type: chart
  data: [[1, 4], [3, -2], [7, 6], [9, -4], [14, 3]]
  x_scale: linear
  x_min: 0
  x_max: 15
  bar_width: 1
  highlight: 2
```

![Elevation changes at irregular distances](chart-survey.png)

## Give Y values an X range

Six counts over twelve hours form six two-hour bins. For a line, the first and last samples instead sit on the two endpoints.

```yaml
- type: chart
  data: [2, 4, 1, 6, 3, 5]
  x_min: 6
  x_max: 18
```

## Electricity prices from a template

See the [complete 384 × 168 example](large_price_example.md) for a preview-only HA package with daily and noon-to-noon views.

For hourly prices, this template supplies just the Y values. Replace the example entity with yours. The highlight is a zero-based list index.

```yaml
- type: chart
  data: >-
    {{ (state_attr('sensor.example_prices', 'raw_today') or [])
       | map(attribute='value') | list }}
  interval_minutes: 60
  highlight: "{{ now().hour }}"
  prefix: "€"
  decimals: 2
```

![Hourly prices with negative midday values](chart-prices.png)

For a normal 96-slot day use `interval_minutes: 15` and `highlight: "{{ now().hour * 4 + now().minute // 15 }}"`. With an existing list variable simply use `data: "{{ prices }}"`. Use `summary: true` to show the minimum, maximum and selected value. For a fixed scale add `y_min: -0.10` and `y_max: 0.50`. The prefix labels the supplied values without converting units.

For a noon-to-noon plot using two complete 96-slot lists, replace `data` with the template below, set `start_hour: 12`, use a 15-minute interval and omit the highlight or supply the index in the combined list.

```yaml
data: >-
  {% set today = state_attr('sensor.example_prices', 'today') or [] %}
  {% set tomorrow = state_attr('sensor.example_prices', 'tomorrow') or [] %}
  {{ today[48:] + tomorrow[:48] if today | length == 96 and tomorrow | length == 96 else [] }}
```

### Optional timed records

On daylight-saving transition days, clock arithmetic can select the wrong index. If a list has `start`, `end` and `value` fields, use `highlight: now`. Supply records directly with timezone-aware ISO strings, or read a list attribute containing native datetimes as in the earlier beta.

```yaml
- type: chart
  entity_id: sensor.example_prices
  attribute: raw_today
  highlight: now
  summary: true
  prefix: "€"
```

This form requires read permission and replaces `data`. Each interval starts inclusively and ends exclusively. Labels use Home Assistant's time zone. Selection compares absolute instants, including repeated hours. If no interval contains the current time, no bar is selected. Schedule a redraw to refresh the image.

## Options and limits

| Field | Behavior |
| --- | --- |
| `kind` | `bar` by default, or `line`. Existing `bar_chart` and `barchart` elements remain supported. Native `diagram` and recorder-backed `plot` are unchanged. |
| `data` | List of Y values, X/Y pairs, X/Y maps, a mapping with `x` and `y` arrays of equal length, or timed records. Numeric strings work. A null Y keeps an empty slot and breaks a line. |
| `x_scale` | `category` keeps input order and repeated labels. `linear` requires strictly increasing numeric X coordinates for explicit pairs. Lines default to linear, bars to category. Explicit X bounds or bar width imply linear. |
| `x_min`, `x_max` | With implicit X, labels span these bounds. With explicit X, bounds must contain all sample centers. Omitted bounds fit the series. |
| `bar_width`, `gap` | Numeric bars use X units and default to 80% of the smallest X spacing. Width cannot exceed that spacing. Bar edges clip at the plot boundary. Equally spaced bars instead use `gap` in pixels, normally one pixel when space permits. |
| `labels` | Optional list of display labels, one per point. Positions stay the same. Crowded labels are skipped. |
| `y_min`, `y_max` | Optional fixed limits. Bars auto-scale to include zero, lines to the data. A fixed range clips the drawing. Summary values retain the original numbers. |
| `axes`, `summary` | Axes and grid default on. The summary defaults off. |
| `highlight`, `fill`, `highlight_color` | Select a zero-based index or `now` for timed records. Series and selection default to `black` and the panel's `accent`. |
| `prefix`, `decimals` | Optional Y label prefix and decimal places (0–10). Default precision follows the scale with at least two decimals when a prefix is present. |
| `interval_minutes`, `start_hour` | Clock labels for equally spaced Y values starting at midnight by default. Use instead of numeric X bounds. |
| `x`, `y`, `width`, `height` | Pixel bounds within the action's rotated layout. Defaults to the remaining canvas from the top left. The nested `data.x` and `data.y` lists contain samples. |
| `visible` | Uses the same visibility rule as other drawcustom elements. |

A bar needs at least one pixel. Lines accept up to 4096 samples. Invalid, empty or entirely missing series, overlapping current intervals and bars that cannot fit raise an action error before any target gets an upload.
