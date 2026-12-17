# Off-Grid Planner for Home Assistant

Forecast-driven advice for off-grid and mobile solar setups (trailers, vans, cabins):

- **Tilt**: when tilting the rig by day is worth it (flat roof arrays lose a lot at low sun). If the rig doesn't
  always park the same way round, point the optional **Tilt direction helper** at a number helper and set where the
  panels face when tilted at each site; the gain (and the advice) follows it (`tilt_direction` on Tilt gain).
- **Shed loads**: which loads to switch off, in *your* priority order, to stay above a reserve for the week.
- **Generator**: when you'll need it, for about how long, and how much fuel, respecting quiet hours.

Existing planners (Predbat, EMHASS, …) optimise grid tariffs and assume the grid is there as a fallback.
This one assumes it isn't.

## How it works

- Weather: Open-Meteo hourly forecast for Home Assistant's home location (rounded to ~1 km), so it follows
  you when your home location follows GPS. Fetched when online and cached, so planning continues offline.
  - **Bad week**: a pooled ensemble of 133 members (31 GFS, 51 ECMWF IFS, 51 ECMWF AIFS). Each member is
    compared with its own model's median, so a model that runs sunnier doesn't skew the ranking; the member at
    the darkest 30% scales the main forecast day by day (0.15.0; the darkest 10% over-saved: simulated, it curtailed
    170-270 Wh/day of sun and left the pack ~55 %, while 30% still never went below the reserve). Status `ensemble`
    shows each model's darkest-30% week
    ÷ its median, to see whether the models agree.
  - **Model comparison**: HRRR, NBM, HRDPS, ECMWF IFS, UKMO and GEM over the next 2 days. Solar today/tomorrow
    get `models_wh` (flat-array solar per model, with the main forecast as `Main`), `models_low_wh` and
    `models_high_wh`. A model outside its domain, or one that doesn't cover a whole day (HRRR stops at 48 h),
    is left out of that day rather than counted as dark.
  - **Smoke and dust**: CAMS air quality (aerosol optical depth, PM2.5, dust, US AQI) for 3 days. Shown, not
    applied to solar: HRRR already models smoke in its radiation, so a derate would count it twice.
  - The forecast and model comparison refresh hourly; the ensemble and air quality (~100 KB, updated 2–4×/day)
    every 6 h, stored separately so the SD card isn't rewriting them hourly. A failed fetch keeps the last good
    data unless you've moved more than 5 km.
- PV: plane-of-array irradiance for flat or tilted panels, a measured low-sun factor for flat roof arrays,
  a per-site horizon factor (open desert < 1 < trees/canyon), temperature derating.
- Loads: an always-on base (baseline, fridge, heating vs outdoor temperature; with a **furnace running sensor** set,
  the heating W/°C is fitted from the last 14 days of real runs × the furnace's watts against the degree-hours
  below 15 °C, once 3 heating days are in) plus two editable to-do lists
  the integration creates (seeded with examples); the plan updates immediately on any edit.
  - **Loads**: what runs and when. `40 W, 24/7, needs inverter` · `1200 W, 0.3 h/day in 7-10` ·
    `60 W, 8-17 weekdays, 10-22 weekends` · `35 W idle, 24/7, supply` (the inverter: loads that need it only run
    while it is on) · `DC` = doesn't need the inverter · `essential` = never shed · check an item off when unused.
    Days: `mon wed fri`, `mon-fri`, `fri-sun`, `weekdays`, `weekends`. Less than daily: `every other day`,
    `every 3 days`, `twice a week`, `3 times per month`, `3 h/week`; these are averaged over every day, because the
    planner can't know which days they fall on.
    **Only after a full charge**: `35 W idle, 24/7, supply, 7-21 unless full` keeps the inverter (and every load
    that needs it) to 07–21, except on a night after the battery reached 100 %: then it stays on that evening and
    the morning after, provided the night stays above the reserve. Works on any load (`NAS: 40 W, 24/7, 18-22
    unless full`). The planner decides each night of the week in order, before any shedding; a full charge it
    measured earlier today counts even after the SOC has dropped again. It only advises: nothing is switched.
    A surplus load (runs only after a full charge): `47 W, 24/7, DC, unless full`. The clause takes hours only
    (`9-10 unless full`); a duty such as `1 h/day in 7-21 unless full` can't be modelled and is reported as a
    problem instead of being dropped silently.
    **Seen**: end a load with `seen <entity>` (`seen binary_sensor.nas_ping`, `seen light.accent`, or a number with
    a threshold, `seen sensor.inverter_output_voltage > 100`; add `unavailable = off` when the entity goes unavailable
    because the load is off, like an inverter's own datalogger) and the planner counts the hours it really runs each
    day. **Load schedule check** compares them with what its schedule gives (normal schedule, no shedding, the
    nights as actually earned) over the last week and lists a problem when a load is more than 30 % off three
    days running. It never changes the plan: fix the hours yourself.
  - **Shed steps**: ordered cutbacks, top first, drag to reorder. The order is your priority: put loads that
    use a lot and that you can live without at the top, and cheap ones you'd rather keep (an 8 W light) near the
    bottom; a load that must never be cut gets no step. Each step cuts one load to a schedule:
    `NAS: 18-22`, `Starlink + router: 8-17 weekdays, off weekends`, `Inverter: off`. Steps apply cumulatively;
    the most restrictive schedule for a load wins, and cutting the inverter also stops the AC loads that need
    it (the advice lists what else each step cuts and how much it saves).
    A step can also **scale** a load instead of cutting it: `Indoor lights: 55 %` keeps the load on its schedule at
    55 % of its watts (for dimmable loads; your automation does the dimming when the step shows in `steps`).
  - Items the planner can't parse are listed in the Status `problems` attribute, and so are a load with watts
    but no hours or schedule (it counts as 24/7), a load model check far from 1 (see Entities), and a duty load (`h/day in …`)
    whose window reaches outside the inverter's hours: its time is spread over the whole window, so that share is lost.
  - Don't list what the base already carries. A listed **fridge** or **furnace** replaces the base's own term (so it
    counts once) and is noted in `problems`; a listed Pi, WLED, toilet fan or BMS/shunt is part of the measured
    baseline, so it is flagged as counted twice: check it off, or refit the baseline after a typical night.
- **Learn a load**: pick it in *Load to learn*, press *Start learning*, keep it off for ~20 s, switch it on
  when *Learning* says so, then off again (or press *Finish learning* in *Average over cycles* mode for
  cycling loads such as an ice maker). The measured battery-side watts replace the estimate in the Loads item.
  Needs a fast battery power sensor (a shunt at ~1 Hz). By day, add a solar power sensor or learn with
  steady sun; a full battery hides load changes.
- Battery: 7-day hourly SOC simulation with curtailment when full, then a shed level **per charge cycle** (noon to
  noon, named by the day it starts: this afternoon, tonight and tomorrow morning share one level, so a pre-dawn
  dip shows up as tonight's shedding, not tomorrow's), as small as possible and never before the battery's last
  full charge (it would only be curtailed); between that charge and the shortfall the steps are spread evenly over
  the cycles, so tonight sheds a few steps rather than tomorrow taking them all, and, if
  every step on every day isn't enough, the earliest generator start that keeps SOC above the reserve. A bad
  spell on Thursday doesn't make you shed on Monday; the plan is redone every hour.
  Steps are taken top first, but then each step above a cycle's deepest one is **put back** if the week still
  keeps the reserve without it (last-resort ones first): when `Inverter: off` is needed it often frees enough for
  the lights above it. Within a cycle a step, once published, stays applied until noon (no flip-flopping on
  forecast noise); a step that changes nothing because a deeper one cuts the same load stays listed.

## Entities

**Power level** (`sensor.off_grid_planner_power_level`): one word for automations and dashboards, with a `reason`
and a `by_day` forecast. Point your lights and optional loads at this instead of at SOC thresholds of their own.

| Level | When |
|---|---|
| `surplus` | tonight is earned: full today (or forecast full) and nothing to shed, so `unless full` loads may stay on overnight |
| `normal` | at most the first two shed steps today (put the painless ones at the top of the list) |
| `conserve` | three or more shed steps today, or the measured SOC within 10 points of the reserve |
| `critical` | a generator is needed even with every step applied, or the SOC within 5 points of the reserve |

The forecast decides; the measured SOC is the backstop (it lets go 5 points higher), so a stale forecast cannot
hide a low battery. **Inverter overnight OK** (binary sensor, unknown until a load says `unless full`) is tonight's
answer on its own, with `reason`, `peak_soc`, `full_at`, the bad-week answer and `by_day`.

Status (`ok` / `tilt` / `shed` / `generator`, with an `advice` attribute), lowest SOC next 7 days
(expected and bad week, with an hourly `soc_forecast` attribute that isn't recorded), reserve reached
without action, solar today/tomorrow, tilt gain (`tilt_direction`, `tilt_direction_from`), shed saving, generator hours / first run / fuel, **Generator first run length** and **Generator energy next 7 days**
(kWh into the battery; both list every recommended `runs` entry with start, end, hours, kWh and fuel, within
the generator's allowed hours), **Shed level** (how many shed steps apply in the current cycle, noon to noon; `steps`
names them and `restored` the ones above the deepest that were put back; before noon that is the
cycle that began yesterday; `by_day` lists every cycle's count, **Shed saving** is what the current cycle's steps save
from now to its end,
`next_shed` the first later day that needs more, and `generator_also_needed` when every step is not enough),
binary sensors for tilt/shed/generator, **Forecast check** (diagnostic: each day after noon the plan's net energy for the next days, solar − load with no
shedding, is kept, about 35 days in its own small store, and scored against the battery: the measured net is the day's
SOC change × capacity; state = the planning scenario's error one day ahead, forecast − measured Wh, negative = too
dark; attributes give every scenario at 1 and 2 days ahead with `days`, `bias_wh`, `mae_wh` and `below`, the share of
days that came out worse than forecast, about 0.3 for a well-calibrated bad week (the 30 % quantile). Net energy, not the lowest
SOC: a gloomy forecast pins the simulated SOC at 0 %. Shedding, tilting or a generator run make real days brighter
than the no-action forecast; a full battery makes them look darker), **Aerosol optical depth** and **PM2.5 forecast** for the current hour
(attributes: 24 h maxima and an hourly `forecast`), **Smoke next 24 h** (PM2.5 forecast to reach 35.5 µg/m³, the
EPA "unhealthy for sensitive groups" level; unknown when the cached forecast no longer covers now), adjustable **Reserve SOC** and **Site horizon factor**, a `week`
attribute on Status (per day: expected and bad-week solar, load, lowest/highest/end SOC, generator hours; not recorded)
for dashboards, and **Load model check**: last night's measured battery discharge ÷ the modelled load for the
same hours (PV is zero at night, so the shunt measures the load exactly). Well above 1 means loads are missing
or underestimated; well below 1 means estimates are too high. Its attributes list the `always_on` draw
(baseline, fridge, furnace averaged over the next 24 h, essential loads) and `baseline_fit_w`, the baseline that
would have matched last night; the **Set baseline from last night** button saves it (available once a night has
been measured). Pick a typical night: anything else the model got wrong that night lands in the baseline too.
`night_profile` lists measured vs modelled watts by hour of night, averaged over the last 14 nights, to show which
hours the model gets wrong.

**Forecast** (`weather.off_grid_planner_forecast`): a standard weather entity served from the cached hourly
forecast: temperature, dew point, humidity, cloud cover, precipitation and its probability, wind, gusts and
direction, with hourly (72 h) and daily forecasts for any weather card. It rides on the planner's hourly
Open-Meteo request (no extra call) and, unlike HA's own weather integrations, **keeps showing the last
forecast when the internet is down**; `forecast_fetched` and `stale` (no fetch for 2 h) attributes say how old it is.
It stays available while the plan itself fails (e.g. the SOC sensor drops out).

**Planned destination** (Phase 2b, 0.9.0): compare autonomy at another site before moving. Call
`offgrid_planner.plan_destination` with `latitude`, `longitude`, `start_date`, `days` (1-31, default 7) and
optionally `soc` (arrival %, default the SOC now), `name` and `timezone` (default HA's). Dates within ~2 weeks use
the Open-Meteo forecast; later dates use the same dates in the last 3 years from the Open-Meteo archive (the middle
year by sunshine is "expected", the dimmest the bad week). The result comes back as the service response and on
**Planned destination** (`sensor.off_grid_planner_planned_destination`: ok / tilt / shed / generator, with
`advice`, `shed_steps` (for the worst day of the stay), `by_day`, `generator_runs` and a per-day `week`). The request and raw weather are stored, so it
replans offline after a restart and when loads or settings change; a failed fetch changes nothing.
`offgrid_planner.clear_destination` forgets it. Same array, loads and generator as home; the site horizon
factor is not adjusted for the new site.

## Development

```bash
python3 -m venv .venv && .venv/bin/pip install pytest ruff uv
# Core tests only (no Home Assistant needed):
.venv/bin/pytest tests/core
# Everything, against a real Home Assistant core (Python 3.14):
UV_CACHE_DIR=.tools/uv-cache UV_PYTHON_INSTALL_DIR=.tools/python .venv/bin/uv venv --python 3.14 .tools/ha-venv
.venv/bin/uv pip install --python .tools/ha-venv/bin/python pytest-homeassistant-custom-component
.tools/ha-venv/bin/python -m pytest
```

Status: early (0.1.0), calibrated on one 1.58 kW flat-roof trailer array in Colorado.

## License

The Unlicense: public domain. See [LICENSE](LICENSE).
