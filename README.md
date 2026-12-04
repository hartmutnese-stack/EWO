# Earth Watch Observatory (EWO)

A weather report for Eastern Flank airspace, electronic warfare signals, and planetary context. One Python script pulls a handful of public ADS-B, tectonic, solar, and optional alert feeds, squeezes the theater telemetry into a single score between 0 and 100, and displays it as a calm status board (`BASELINE` when things look routine, `CRITICAL` when they don't).

I built this as a sibling to [Open Market Weather](https://omw.hartmut-nese.workers.dev) to track what public transponder and geophysical feeds actually show around Eastern Europe and the Black Sea, compared against their own hour-of-day and weekday baseline instead of social-media noise. It's a rough heuristic: the weights and scaling ranges are my own guesses and I haven't backtested any of it. Please don't treat it as an early-warning system or real-time combat radar.

- Dashboard: https://ewo.hartmut-nese.workers.dev
- Telemetry JSON: https://ewo.hartmut-nese.workers.dev/earth.json
- Plain text: `curl -sL https://ewo.hartmut-nese.workers.dev/earth.txt`

[![Earth Watch](https://ewo.hartmut-nese.workers.dev/badge.svg)](https://ewo.hartmut-nese.workers.dev)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://opensource.org/licenses/MIT)

## Why an observatory instead of a radar map?

Civilian airspace over Ukraine is closed, and military jets or tactical drones inside an active war zone do not transmit ADS-B. Plotting a live radar map over an empty country gives a false sense of coverage and misses the actual picture.

Instead of pretending to track covert flights directly, this observatory watches the visible perimeter: NATO ISR and tanker flights operating with ADS-B in international or allied airspace, civilian aircraft experiencing GPS/GNSS degradation near the borders, and optional regional air-raid alerts. Rather than judging raw counts in isolation, it tracks how far today's activity sits from the same time-of-week median.

## What goes into the theater index

| Sector | Base weight | What it looks at | Source |
| :--- | :--- | :--- | :--- |
| Eastern Flank airspace | 0.50 | Military-flagged airborne targets across 4 perimeter boxes (ISR, tankers, logistics, other) | adsb.lol (`/v2/mil`), adsb.fi failover |
| GNSS / EW interference | 0.35 | Share of unique civilian `adsb_icao` flights with `nac_p < 8` across 4 sub-cells (3-run window, Wilson 95% lower bound) | adsb.lol (`/v2/point`), adsb.fi v2 failover |
| Ukraine air alerts *(optional)* | 0.30 | Active oblast-level air-raid alerts (enabled only when `EWO_ALERTS_TOKEN` is set) | alerts.in.ua |

Weights are normalized dynamically across active, non-fallback sectors. When `ua_alerts` is disabled, airspace gets ~59% and GNSS gets ~41%. When only one theater sector has usable data (for example when civilian traffic is too thin at night), the weights shift to 100% on that sector and the `ELEVATED` thresholds automatically step up to absorb single-sector noise.

Two planetary feeds run alongside the theater index as separate **Planetary Context** without polluting the regional score:

| Context feed | What it looks at | Source |
| :--- | :--- | :--- |
| Global tectonic activity | M4.5+ earthquakes in the last 24h, M6+ count, peak magnitude, and tsunami flags | USGS GeoJSON (`4.5_day.geojson`) |
| Space weather | Planetary `Kp` index and NOAA `R`/`S`/`G` storm scales | NOAA SWPC |

### Baselines and scoring

Once enough history builds up in `history.csv`, each theater sector is scored against its own **time-of-week median** (matching weekday vs. weekend within a ±2 hour UTC window, excluding the most recent 8 hours so an ongoing surge doesn't pull its own baseline upward). Until a time bucket has at least 8 observations, it falls back to a 7-day rolling median (minimum 12 points), and before that to an uncalibrated warm-up scale.

For GNSS interference, the script runs two 250 nm point queries (Black Sea and Baltic) and slices the results locally into four smaller sub-cells (`black_sea_south`, `danube_west`, `kaliningrad_suwalki`, `baltic_sea`) whose corners stay inside the query radius. Aircraft are deduplicated by unique ICAO hex across up to three runs inside a 2-hour window (stored locally in `state.json`), counting a hex as degraded if it reported `nac_p < 8` in any run inside that cell. Each cell gets a Wilson 95% confidence interval, and the sector is scored from the peak cell's lower confidence bound (`ci_low`) so tiny night-time samples don't trigger false spikes.

## Things to know before you trust it

- **Thresholds are guesses.** All weights, load multipliers (`ISR * 3`, `Tanker * 2`, `Logistics * 1`), and band cutoffs are hand-picked. Every run appends per-sector scores and raw values to `history.csv` (tagged with `schema_ver`) so thresholds can be calibrated against real data later. Incompatible older CSV headers are automatically rotated to `history_legacy*.csv`.
- **Transponder bias.** Military ADS-B only shows aircraft that choose to turn their transponders on. Zero visible ISR tracks does not mean nothing is flying.
- **Aircraft classification is heuristic.** Roles (`isr`, `tanker`, `logistics`, `other`) rely on ICAO type codes and callsign prefixes. Contractor-operated aircraft or unlisted registrations fall into `other`.
- **GNSS degradation is a proxy.** Military and MLAT targets are excluded because many naturally report `nac_p = 0`. Even among civilian `adsb_icao` flights, older avionics or boundary transitions can add baseline noise.
- **Thin traffic at night.** A GNSS sub-cell needs at least 8 unique civilian aircraft across the 3-run window to count. When all four cells fall below 8, `ew_gnss` reports `None` (`LOW_COVERAGE`), drops out of the composite normalization, and temporarily freezes status step-downs.
- **Airspace boxes are coarse.** Rectangular bounding boxes around the Black Sea, Danube, Eastern Poland, and the Baltic inevitably catch some routine non-conflict transit traffic.
- **Failovers and fallbacks.** ADS-B endpoints are spaced by `1.1s` to respect public rate limits (`1 req/s`). If `adsb.lol` fails, returns `< 5` military targets globally, or returns an empty point query, the script fails over to `adsb.fi`. Partial GNSS outages stay in the composite with degraded quality; if every theater feed fails, the script holds the last valid `smoothed_raw` score instead of logging fake numbers.
- **Data quality.** `data_quality` turns upstream outages and `LOW_COVERAGE` (when fewer than half of GNSS sub-cells are observed) into a 0–100 score (`HIGH` >= 90, `MEDIUM` >= 70). `run_status` becomes `DEGRADED` whenever any feed is on `FALLBACK` or `LOW_COVERAGE`.

## Run it

```bash
git clone https://github.com/hartmutnese-stack/open-market-weather.git
cd open-market-weather
python3 engine.py
