# A 384 × 168 electricity price display in six drawing elements

[Open the complete Home Assistant package](large_price_example.yaml). It adds a separate preview script for two views of a quarter-hour tariff. Both use the same chart and five labels. The only place that knows the shape of the price sensor is the example YAML.

| Before | After |
| --- | --- |
| ![Existing noon-to-noon layout recreated with synthetic prices](price-transition-before.png) | ![Beta noon-to-noon preview on the same series](price-transition.png) |
| 1,037 lines in the transition script, 124 drawing elements | 103 lines for the entire reusable package, 6 drawing elements |

Both images show the same synthetic prices at 18:37 local time, with the 18:30 interval in red. The first is a reconstruction of the existing payload with its fonts and the current renderer. The second is the actual Home Assistant dry-run preview with the bundled font. Neither image is a photograph of a tag.

## What disappeared

The old transition view draws 96 rectangles individually. Each one works out its own position, clips its own price, and tests whether it represents the current quarter-hour. A separate marker looks up the current pixel in repeated 96-entry lists. For example, the first two rectangles are equivalent to this abridged excerpt.

```yaml
- type: rectangle
  x_start: 39
  x_end: 40
  y_start: "{{ [10, [148, 148 - (prices[0] / 0.50 * 138) | round] | min] | max }}"
  y_end: 148
  fill: "{{ 'red' if slot == 0 else 'black' }}"
- type: rectangle
  x_start: 42
  x_end: 43
  y_start: "{{ [10, [148, 148 - (prices[1] / 0.50 * 138) | round] | min] | max }}"
  y_end: 148
  fill: "{{ 'red' if slot == 1 else 'black' }}"
# Another 94 bars, the grid, labels and marker follow.
```

With a prepared list of numbers and a zero-based index, this is the ordinary fixed-scale noon-to-noon chart.

```yaml
- type: chart
  data: "{{ prices }}"
  start_hour: 12
  interval_minutes: 15
  highlight: "{{ slot }}"
  highlight_color: red
  y_min: 0
  y_max: 0.50
  prefix: "€"
  decimals: 2
```

The complete package also checks the time window, handles daylight saving, selects a scale and positions the red text. It replaces the fixed daily and variable-scale daily layouts as well as the transition view. The previous two daily definitions shared a 66-line Jinja macro. No custom template installation is needed for this package.

## Preview it

Use [beta 4.0.4.3b2](https://github.com/DrBlokmeister/Home_Assistant_Integration/releases/tag/4.0.4.3b2) in a test instance. The generic `chart` element is absent from 3.x and the published 4.0.4.3b1 beta. Follow the [3.x migration guide](../upgrade-from-3.md) before considering a production upgrade. Retain the existing entries, registry and automations.

Load [large_price_example.yaml](large_price_example.yaml) as an HA package. If using a split scripts file, copy just the mapping under `script:`. Reload scripts. Run **Preview large electricity price chart** with a 384 × 168 tag and the quarter-hour price sensor. The input must provide EUR/kWh, a numeric current state and `raw_today` records with `start`, `end` and `value`. The noon view also needs `raw_tomorrow`. The separate hourly sensor for smaller tags has a different interval.

An existing caller with a `display_device_id` variable can use this action. Substitute your quarter-hour sensor and choose the two options below.

```yaml
- action: script.preview_large_price_chart
  data:
    display_device_id: "{{ display_device_id }}"
    price_sensor: sensor.example_quarters
    noon_to_noon: true
    auto_scale: false
    sleep_duration: "{{ sleep_duration | default(600) }}"
```

| View | `noon_to_noon` | `auto_scale` | Range |
| --- | --- | --- | --- |
| Today | false | false | Midnight to midnight, €0–€0.50 |
| Today with negative prices | false | true | Midnight to midnight, expands beyond €0–€0.50 as needed |
| Transition | true | false | Today at noon through tomorrow before noon, €0–€0.50 |
| Transition with negative prices | true | true | Same noon window, expanding scale |

![Daily preview with a highlighted negative price and a zero baseline](price-day-negative.png)

- **Time and selection.** On an ordinary day the transition uses slots 48–95 from today and 0–47 from tomorrow. The script compares timestamps to handle 92- and 100-slot windows too. Before noon, today's noon window is still in the future, so no bar is selected. The clock, date and current price still refer to now. With incomplete data the script leaves the previous preview intact.
- **Prices.** Red Max and Min use the complete displayed window. Current uses the source's live state. Fixed scale clips negative bars at zero, as in the original. The summary retains the actual minimum. Auto scale includes negative values and keeps at least the original €0–€0.50 range.
- **Layout.** The chart supplies the axis labels, horizontal grid and small selection marker. It spaces bars uniformly, omits the old vertical guides and replaces the separate triangle. The overlays retain the original corners. Optionally pass `caption_font: "SF Pixelate 10pt/SF Pixelate Bold.ttf"` if that font is installed under the configured font folder. The examples use the bundled font.
- **Delivery.** The package keeps queued execution, device targeting, white background, zero rotation, ordered dithering and the 600-second TTL default. It sets `dry-run: true` unconditionally. Look at the tag's image entity. The example creates no schedule and sends no display updates.
