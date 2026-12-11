# Model card

What each learned model predicts, what it was trained on, how wrong it is, where it fails and how
to switch it off. Numbers come from the files in `data/evaluation/` and `data/models/` written by
each model's command (see [development.md](development.md#train-and-score-the-models-optional)).

| Model | Predicts | Helps? (cross-validated) | Locked days | Used by the planner |
|---|---|---|---|---|
| [Daily GHI bias correction](#daily-ghi-bias-correction) | Tomorrow's to 3 days' daily solar exposure | Yes: 24–26 % lower error than the raw forecast | Not opened yet | No |
| [Live nowcast blend](#live-nowcast-blend) | Array power for the next 2 h | Yes for the first hour (38 % at 15 min, 12 % at 1 h); nothing after 90 min | Not opened yet | No |
| [Multi-model weights](#multi-model-weights) | Daily solar exposure from a mix of weather models | Yes: 9–16 % lower error than the best single model | Not opened yet | No |
| [Plan explainer](#plan-explainer) | Plain-language answers about the plan, from its numbers | 5 of 5 test questions answered from tool numbers only (one run, 2026-11-30) | n/a | Sample plan only |

## How the models are judged

- **Split by day, never by row.** The last two days of the reference race (BWSC 2025,
  2025-08-28 and 2025-08-29) are locked, and the day either side of them is not trained on either
  ([test-plan.md](test-plan.md)). Every number below comes from the other days.
- **Locked days are opened once, in week 5**, and reported here whatever the result. A model that
  does not beat its reference there is dropped. Until then this card shows cross-validated results
  only, which can be optimistic.
- **Skill** = 1 − RMSE(model) ÷ RMSE(reference): 0 means no better than the reference, negative
  means worse. RMSE is the root mean square error; bias is the mean of predicted − measured.
- **Baselines.** Every model is also compared with persistence (what was just measured
  carries on) and clear sky (pvlib's cloudless sky). A model that cannot beat these is not shown
  as useful.

## Daily GHI bias correction

**Predicts** the error of a weather forecast's daily solar exposure (global horizontal
irradiance summed over a local day, MJ/m²), 1 to 3 days ahead, and adds it to the forecast.
Classic Model Output Statistics with a small LightGBM model (7 leaves, depth 3, 150 trees, not
tuned). Daily only: the ground truth has no hourly values, so the model cannot correct the shape
of a day. Code: `correct/ghi_bias.py`; model: `data/models/ghi_bias.txt` and `.json`.

**Inputs:** the forecast's daily total, lead day (1–3), weather model (ECMWF, GFS, ICON), mean
forecast cloud cover while the sun is up, and the highest sun elevation that day. By gain, the
forecast's own total matters most, then sun elevation (latitude and season); lead day is unused.

**Trained on** 11 Bureau of Meteorology stations along the route, 2025-07-28 to 2025-09-26
(the race ±28 days, minus the locked days and their neighbours): 57 days, 5,643 rows. The truth
is BoM's daily global solar exposure, which is **derived from satellite images**, not measured by
an instrument at the station; the model learns to match that product. The forecasts are what each
model said 1, 2 and 3 days before (Open-Meteo Previous Runs).

**Error** (cross-validated over 5 blocks of days, MJ/m² per day; the average day is 18.9):

| Lead | Raw forecast RMSE | Corrected RMSE | Skill vs raw | Persistence skill | Clear-sky skill |
|---|---|---|---|---|---|
| 1 day | 2.01 | 1.52 | +0.24 | −0.47 | −0.31 |
| 2 days | 2.08 | 1.55 | +0.26 | −0.45 | −0.26 |
| 3 days | 2.30 | 1.75 | +0.24 | −0.35 | −0.15 |

The correction helps at every station and every lead day. By what the forecast said (known in
advance):

| Forecast says | Rows | Raw RMSE / bias | Corrected RMSE / bias |
|---|---|---|---|
| Cloudy (< 60 % of clear sky) | 378 | 5.07 / −4.11 | 2.80 / −0.05 |
| Partly cloudy | 1,199 | 2.86 / −1.21 | 2.56 / −0.10 |
| Clear (≥ 90 % of clear sky) | 4,066 | 1.32 / +0.82 | 0.99 / −0.02 |

**Locked days:** not opened yet. Week 5: `python -m solar_race_planner.correct.ghi_bias --open-locked`.

**Known failure cases**

- **Days that turn out really cloudy.** On the 24 station-days measured below 60 % of clear sky,
  the correction makes things worse: RMSE 4.28 → 4.85 MJ/m², bias +1.10 → +4.01. It has learned that
  cloudy forecasts are usually too dark, so it brightens them, and only about half of these days
  were forecast as cloudy at all. These are the days that matter most for the battery: **use it for
  the expected (P50) plan, never to make the pessimistic (P10) plan sunnier.**
- **Season drift.** Error grows in late September (more cloud): corrected RMSE about 2.0 there,
  against 0.9–1.5 earlier. A different race month needs retraining on that month.
- **Few independent samples.** 3 weather models × 3 lead days share each station-day, and nearby
  stations share weather: about 600 independent station-days, not 5,643.
- **One region, one season.** Trained on the Darwin–Adelaide route in the dry season. Not valid
  elsewhere without retraining.

**Switch it off:** nothing uses it yet; plans use the raw forecast. Deleting `data/models/ghi_bias.*`
removes it.

## Live nowcast blend

**Predicts** array power (or irradiance) for the next 2 hours by blending the car's measured
sunlight into the forecast: clearness = measured ÷ modelled clear-sky array power (15-minute rolling
median, only while driving with the sun at or above 10°, capped at 1.2), then
`forecast × (1 − w) + clearness × clear sky × w` with `w = exp(−lead / τ)`; the forecast alone
beyond 2 h. One tuned number, τ. Code: `correct/nowcast.py`; settings: `data/models/nowcast.json`.

**Tuned on** the exploring days of the reference race, 2025-08-25 and 2025-08-26 (race days neither
locked nor next to a locked day; the first race day has no array data), about 50 forecasts per lead
time. **These inputs are temporary:** a 1-minute extract of one car's race telemetry, with km
integrated from speed (no GPS; positions drift up to about 580 km behind by the end), an ECMWF
history along the route taken from the run one day earlier, and a car profile whose array size was
fitted to the car's median power on the exploring days. The race telemetry and the historical forecasts will replace them.

**Chosen τ = 90 min**, but anything from 45 to 120 min is within 1 % RMSE (56.2–56.9 W): read it as
"about an hour or more", not a precise value.

**Error** (exploring days, array power in W; a typical value is 537 W):

| Lead | Raw forecast RMSE | Nowcast RMSE | Skill vs raw | Persistence skill | Clear-sky skill |
|---|---|---|---|---|---|
| 15 min | 66.8 | 41.2 | +0.38 | −0.70 | −0.05 |
| 30 min | 66.8 | 49.9 | +0.25 | −0.98 | −0.05 |
| 60 min | 66.8 | 58.6 | +0.12 | −1.50 | −0.07 |
| 90 min | 64.0 | 62.9 | +0.02 | −2.29 | −0.06 |
| 120 min | 65.5 | 67.5 | −0.03 | −3.19 | −0.06 |

It helps most when clouds are passing at the moment of the forecast (clearness below 0.8: RMSE
91.5 → 68.0 W) and less in clear sun (59.4 → 50.3 W).

**Locked days:** not opened yet. Week 5: `python -m solar_race_planner.correct.nowcast --car <car.yaml> --open-locked`.

**Known failure cases**

- **No gain after about 90 minutes**, and a slight loss at 2 h (−3 %). Beyond the first hour it is the forecast.
- **No measurement, no nowcast.** At stops, below 10° sun and in the first 15 minutes after them
  it falls back to the forecast (20 % of the forecasts tested).
- **A tiny, sunny sample.** Two mostly clear days. It has not been tested on a day with long cloud.
- **Depends on the array model.** Clearness divides by modelled clear-sky power from a flat-panel
  model; a wrong car profile or heavy tilt (e.g. charging at a stop) shifts it.

**Switch it off:** nothing uses it yet; plans use the forecast alone. Deleting
`data/models/nowcast.json` removes it.

## Multi-model weights

**Predicts** daily solar exposure as a mix of several weather models, with weights per lead day
that are ≥ 0 and sum to 1 (constrained least squares). It only mixes the models, never rescales
them. A stretch goal: kept only if it beats the best single model. Code: `correct/model_weights.py`;
weights: `data/models/model_weights.json`.

**Trained on** the same stations, days and truth as the bias correction: ECMWF, GFS and ICON at lead
days 1–3, 1,881 station-day-lead rows. ACCESS-G is missing: Open-Meteo keeps
no past runs for it.

**Weights** (ECMWF / GFS / ICON): 1 day 0.40 / 0.12 / 0.47; 2 days 0.43 / 0.14 / 0.43; 3 days
0.52 / 0.08 / 0.40.

**Error** (cross-validated, MJ/m² per day; the best single model is chosen without the held-out days):

| Lead | Best single RMSE | Plain mean | Weighted | Skill vs best single |
|---|---|---|---|---|
| 1 day | 1.87 | 1.63 | 1.59 | +0.15 |
| 2 days | 2.00 | 1.72 | 1.68 | +0.16 |
| 3 days | 2.04 | 1.92 | 1.86 | +0.09 |

Most of the gain comes from averaging: ECMWF tends to forecast too sunny and ICON too dark, so their
errors cancel. Learned weights add only 2–3 points over the plain mean. It does not beat the bias
correction (about 1.53 alone); combining the two is not built.

**Locked days:** not opened yet. Week 5: `python -m solar_race_planner.correct.model_weights --open-locked`.

**Known failure cases**

- **No stable best model.** ICON and ECMWF swap places between blocks of days, which is also why
  the mix wins; if one model clearly improves, the weights need relearning.
- **Same data limits as the bias correction:** satellite-derived daily truth, one region and season,
  about 600 independent station-days.

**Switch it off:** nothing uses it yet. Deleting `data/models/model_weights.json` removes it.

## Plan explainer

**Answers** strategists' questions about the plan ("why slow down at km 1,200?", "what if clouds
arrive 1 h early?") in two to five sentences. Google Gemini (default `gemini-3.8-flash`, on the free
tier) calls three tools (plan summary, conditions at a km, run a scenario) and writes the answer.
Free-tier content may be used by Google to improve its products, so the plan's numbers and the
questions are sent; don't point it at confidential plans on the free tier. It is not trained: it is a system prompt and
tool definitions. Code: `assistant/`; endpoint: `POST /assistant`.

**Numbers only from the tools.** Every number in an answer must appear in a tool result or the
question (rounding allowed). An answer that fails the check is sent back once for a rewrite and then
withheld. The check catches invented numbers, but a small number that happens to match some value in a
tool result still passes. Every tool call is logged by the API and returned with the answer.

**Data:** the stored plan the app shows (`serve/plan_source.py`). The tests use a labelled sample
plan instead (`tests/assistant/sample_plan.py`: made-up clouds and wind, a stand-in planner, battery
use from the energy model).

**Offline:** without `GEMINI_API_KEY`, or when the Gemini API fails, fixed templates answer the demo
questions from the same tools and decline everything else.

**Error:** one live run on 2026-11-30 (free tier), with the opt-in tests (`pytest -m live`, with
`GEMINI_API_KEY` set): the two demo questions and three it cannot answer. All five answers used the
right tool and passed the number check first time. On km 1,200 it said the car is not slower there
(76.8 against 66.3 km/h); the motor temperature, a bigger array and next year's weather were declined
as not in the plan. They were answered by the fallback model `gemini-3.5-flash-lite`: `gemini-3.8-flash`
was answering 503 (overloaded) and 429 (free-tier limit) that day. Wording can be clumsy ("the finish
time changes by -25 minutes"). Five questions is a smoke test, not a measured error rate.

**Availability:** on the free tier the main model is often busy. A busy (429/503) or hanging model is
retried for a few seconds, then `SRP_ASSISTANT_FALLBACK_MODEL` takes the question; when both are busy
it gives the canned answers.

**Known failure cases**

- **Wrong premises.** In the test sample plan the car does not slow down at km 1,200 (it is 10.5 km/h above
  average); a good answer says so. The canned answer does; the live answer depends on the model.
- **Questions the tools don't cover** (motor temperature, a different car, next year's weather): it
  should say the plan doesn't tell it. The number check stops made-up figures, not vague wording.
- **Cost and abuse.** Each live question is a paid API call with up to 6 turns. Live questions are
  capped (`SRP_ASSISTANT_PER_MINUTE` per client, `SRP_ASSISTANT_PER_DAY` overall; beyond them, canned
  answers), but the endpoint has no authentication, and the caps are per process and reset on restart.

**Switch it off:** remove `GEMINI_API_KEY`; it then gives only the canned answers.

## Data sheet

| Data | Used by | Source and licence | Limits |
|---|---|---|---|
| Past forecasts at the stations | Bias correction, multi-model weights | Open-Meteo Previous Runs API (ECMWF IFS 0.25°, GFS, ICON), CC BY 4.0 | Runs 1–3 days old only; no ACCESS-G |
| Daily solar exposure at 11 stations | Bias correction, multi-model weights | Bureau of Meteorology, "© Commonwealth of Australia, Bureau of Meteorology"; may not be reproduced or supplied without permission, so it stays in `data/` | Satellite-derived daily totals, not ground measurements |
| Reference race telemetry (temporary) | Nowcast blend | A 1-minute extract of one car's race logs, kept in `data/` and anonymous in all outputs | No GPS; first race day has no array data; the full race telemetry will replace it |
| Route forecast history (temporary) | Nowcast blend | Open-Meteo Previous Runs API (ECMWF), CC BY 4.0 | Every hour from the run one day earlier; the historical forecasts will replace it |
