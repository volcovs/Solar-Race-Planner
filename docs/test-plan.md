# Test plan

## Locked days (QA-07)

The last two days of the reference race, **2025-08-28 and 2025-08-29**, are locked
(`reference_race.locked_days` in `configs/race.bwsc.yaml`). Nobody trains, tunes or looks at
results, plots or metrics on them before week 5; then they are opened once and reported whatever
the result. The days next to them (2025-08-27 and 2025-08-30) are not trained on either, since
weather lasts several days.

| Model | Trained and tuned on | Locked days scored with |
|---|---|---|
| Daily GHI bias correction (AI-02) | the reference window (±28 days) minus the locked days and one day either side; cross-validated over 5 contiguous blocks of days, with the day either side of each held-out block left out too | `python -m solar_race_planner.correct.ghi_bias --open-locked` |
| Multi-model weights (AI-04) | as the daily GHI bias correction; each block's weights and best single model chosen without it or its neighbours | `python -m solar_race_planner.correct.model_weights --open-locked` |
| Live nowcast blend (AI-03) | its decay constant, on the exploring days: race days neither locked nor next to a locked day | `python -m solar_race_planner.correct.nowcast --car <car.yaml> --open-locked` |

If a model does not beat the raw forecast on the locked days, it is dropped.
