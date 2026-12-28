# Changelog

Notable changes per release. Releases are published on GitHub (HACS reads them);
beta pre-releases are tagged `X.Y.ZbN`.

## 1.0.45
- **Chores workouts show their name** instead of "Activity 119" in the
  sensors and the workouts calendar, past workouts included (issue #6). If
  you typed "Activity 119" in an automation filter or in the Sport colours
  option, change it to "Chores".

## 1.0.44
- **Stretching workouts show their name** instead of "Activity 58" in the
  sensors and the workouts calendar, past workouts included (issue #6). If
  you typed "Activity 58" in an automation filter or in the Sport colours
  option, change it to "Stretching".

## 1.0.43
- **New personal record: an event, a trigger and a blueprint.** When a
  workout from the last 7 days beats one of your records (farthest, longest,
  hardest, biggest climb, fastest pace, longest streak, or a best effort
  over 1 km, 5 km, 10 km, a half or a full marathon), Home Assistant gets a
  `suunto_app_new_record` event with the record, the new value and the old
  one. It shows in the logbook ("Cycling: farthest workout 84.2 km (was 80.1
  km)"), as a new *Personal record* event entity, as a *New personal record*
  trigger in the automation editor (filter by record and sport), and the
  `suunto_app_new_workout` event now lists the records that workout broke.
  A fresh install, a first best effort over a distance, or an older workout
  found by the weekly history scan announce nothing. New blueprint *New
  Personal Record* (13 blueprints).
- **Fewer requests to Suunto**, same data:
  - the hourly poll fetches workouts from the last 7 days only (one page);
    the whole 90-day window comes every 6 hours, after a start and on Sync
    now, and the workouts in between are held as before;
  - the lifetime totals are fetched when a new workout arrives (and once
    more an hour later, as Suunto can update them late), otherwise every 6
    hours. A failed fetch keeps the last totals instead of blanking them;
  - between 23:00 and 4:00 the live poll runs at most once an hour and the
    hourly one at most every 3 hours. The first poll after midnight always
    runs (today's steps start over), and Sync now always fetches;
  - diagnostics show how many requests went to Suunto since the start, per
    endpoint, with an estimate per day.
- **Tidier device page.** *Last sync* moves to Diagnostic and the two
  automatic AI switches to Configuration, so the main list holds your data.
  Entity ids and automations do not change.
- **Fix the Sport colours straight from Repairs.** The notice about lines
  that match no sport now has a Fix button: it opens the whole Sport colours
  option as text, with the lines that do not work and the known sports
  above it. Saving reloads the integration and checks the lines again; no
  trip to Configure > General settings needed.
- **The calendar link for others** (Configure, `.ics`):
  - an address with a letter outside plain ASCII in it (a typo, `ą` in
    place of `a`) answered with an internal error (500) and a traceback in
    the log; it now answers 404 like any other wrong link;
  - while the integration reloads, or cannot start because Suunto does not
    answer, a good link answers "try again later" (503, with Retry-After)
    instead of 404. Some calendar apps drop a subscription that answers 404;
  - turning the link off now drops it even when the reload that follows
    fails. Before, the old token stayed in that case, and turning the link
    on again brought the old link back instead of a new one.

## 1.0.42
- **"Last night" means last night everywhere.** 1.0.41 fixed the AI insight;
  the same older night could still show up as last night in four more
  places while the watch had not synced: the daily brief ("Slept 7.5 h"),
  the sleep sensors' `stale` attribute (and so the "No sleep from last
  night" chip on the sleep cards), the Last night's sleep condition, and
  Assist. All of them now share one test: last night is the night before
  today, with the day turning over at 4:00, not at midnight, so at 00:30
  the night before is still the one meant. Without it:
  - the daily brief says there is no sleep from last night and leaves out
    the HRV status;
  - the sleep sensors keep showing the newest night they have, with
    `stale: true` and its date;
  - the Last night's sleep condition does not pass;
  - Assist gets `last_night: not_synced_yet` and the older night under
    `newest_synced_night`, and its readiness answer leaves out last night's
    sleep, HRV and resting heart rate.
  Readiness itself still uses the night before until noon, as before, so it
  does not jump on a late-morning sync.

## 1.0.41
- **The AI insight no longer passes an older night off as last night.** When
  the watch had not synced last night yet, the AI could get the night
  before it (that night still counts as current until noon, so readiness
  does not flicker on a late-morning sync) and describe it as last night.
  The AI now gets only last night: if it is not there, the analysis is told
  that last night's sleep is missing, says so in the sleep section and
  judges only the dated trend of earlier nights. The fallback-hour run
  waits for a missing night up to 3 hours, as it already did for a night
  still in progress, and once the night arrives later the same day the
  analysis runs again with it (also when it surfaces after a restart).

## 1.0.40
- **A notice when a Suunto data stream stops coming in.** Sleep, recovery,
  workouts, the 24/7 activity and the other streams are fetched side by
  side, and one failing used to go unnoticed: its sensors just kept their
  last values. Each stream's successes and failures are now recorded; one
  failing nonstop for 6 hours raises a Settings > Repairs notice naming it,
  with the last error and the last success, and the notice goes away by
  itself after the next success. Settings > System > Repairs > System
  information lists the streams with errors.
- **Fuller diagnostics.** The downloaded diagnostics now also hold the
  integration and Home Assistant versions, the settings, how each
  coordinator and each data stream is doing, the open Repairs notices, the
  stored history and the state of the AI runners. Everything personal is
  redacted, now including the calendar link's secret and your own notes for
  the AI.
- **Copy workouts to a calendar.** New action `suunto_app.sync_calendar`:
  copies your workouts into a calendar of your choice (Google Calendar, a
  Local Calendar) and keeps the copies in step: a workout edited or deleted
  in the Suunto app is updated or removed there too, and events added by
  hand are never touched. Options: the last `days` (30), only some
  `sports`, a title `prefix`, `dry_run`. New blueprint **Copy Workouts To
  A Calendar** runs it after every new workout and once a day (12
  blueprints).
- **Gear service as a to-do list.** A Gear service list with one item per
  piece of gear under Configure > Gear: "to do" once its service interval
  is reached, with the distance against the interval. Ticking it off is the
  same as Configure > Gear service: the counter starts again from 0 km.
- **The last workout's route as an image.** A new image entity draws the
  route of the last workout, coloured by speed, with the start and the
  finish, for a notification or a picture card. Drawn from the track the
  integration already has; empty after an indoor workout.

- **Sport colours.** Every sport gets its own colour, the same in every
  companion card (from ha-suunto-cards 0.25.0): the Lifetime by sport
  sensor's new `sport_palette` gives each sport a slot 1-12 of the cards'
  palette, assigned once (most workouts first) and kept, so a sport no
  longer changes colour when another one overtakes it this week. Your own
  colours go under Configure -> General settings -> Sport colours, one
  "Cycling: #2e7e9e" a line (`sport_colors`); a line that matches no sport
  is listed in `sport_colors_unmatched` and in a Repairs notice.
- **Recent workouts carry PTE and route achievements.** Each entry of the
  Recent workouts sensor's `workouts` gained `pte`, `achievements` (raw, as
  Suunto sends them) and `route_ranking`, for the new What's New card.
- **Configure: "Intervals and fuel figures" is now "General settings"**, as
  it also holds the calendar link and the sport colours.
- **Calendar link for others.** A new option under Configure -> General
  settings, off by default: a private `.ics` link to the workouts calendar (the last
  90 days) for a coach or a partner to subscribe to on their phone or in
  Google Calendar, without a Home Assistant account. The link is in a new
  diagnostic sensor, Calendar link. Anyone with the link sees the workouts
  (sport, distance, duration, heart rate, TSS, PTE), never the route, the
  start position, the sleep or the readiness. Turning the option off and
  on again gives a new link and the old one stops working. The feed is
  built from the workouts the integration already has, so a phone checking
  it never makes the integration ask Suunto for more.
- **Ukrainian, Russian, Finnish, Swedish, Danish, Norwegian (Bokmål) and
  Czech** (15 languages now). Entity names, Configure, actions, triggers
  and conditions, repairs, logbook lines, the daily brief, personal
  insights and the labels of the AI reports; the AI language option lists
  them all.
- **Fixed: a second weekly AI summary after changing its day or hour.**
  Moving the weekly summary under Configure after this week's summary had
  gone out sent another one at the new time. A scheduled summary now
  counts as done for six days.
- **Fixed: events found at startup could be missed on Home Assistant
  before 2026.7.** A workout or a wake-up that synced while Home Assistant
  was starting is held until the start has finished; it now goes out five
  seconds after that, because older versions arm automation triggers only
  then.

## 1.0.39
- **Suunto triggers and conditions in the automation editor.** Add trigger
  and Add condition now list Suunto's own entries, with fields instead of
  event names and templates (Home Assistant 2025.12 or newer). Triggers:
  **New workout** (sport, minimum distance, minimum duration, commutes
  only/excluded, only with a route record), **Woke up** (slept less or
  more than, readiness below) and **AI report ready** (daily, weekly or
  either). Conditions: **Recovering**, **Workout today** (optionally a
  sport), **Readiness** (above/below), **Training suggestion** (one of
  rest/easy/moderate/hard) and **Last night's sleep** (more/less than; a
  night not synced yet does not pass). Each takes an optional account. The
  `suunto_app_*` events stay as they were; the triggers listen to them and
  give the same data as `trigger.data` and `trigger.event.data`. The
  new-workout event gained `achievement_count`.
- **Read-only actions with a response.** `suunto_app.get_workouts`,
  `get_sleep`, `get_readiness`, `get_training_load`, `get_today`,
  `get_totals`, `get_records` and `get_insights` return the same answers
  Assist gets from its Suunto tools, for scripts and templates
  (`response_variable`). Dates and times come as ISO 8601 in local time.
  No request to Suunto, nothing changed.
- **Logbook entries.** New workouts, wake-ups and AI reports show up as one
  readable line in the logbook, e.g. "new workout: Cycling, 32.4 km,
  1:12 h, TSS 85" or "woke up after 7:40 h of sleep, readiness 72", in the
  server language, under the matching event entity.
- **System information.** Settings > System > Repairs > System information
  has a Suunto section: whether both Sports Tracker servers are reachable,
  how many accounts are loaded, whether the last daily and activity updates
  worked, when the watch last synced, the workouts in the 90-day window
  and whether the AI is set up. No account name or e-mail, so it is safe
  to paste into an issue.
- **Two new blueprints (11 now).** **Bedtime Reminder** counts back from
  the next alarm on your phone (the Companion app's "Next alarm" sensor)
  by your sleep goal plus the time to fall asleep and reminds you in time
  to wind down. **Good Weather For A Workout** checks a weather entity's
  forecast for today or tomorrow at the hour you pick and runs your action
  when the temperature, rain and wind are right and your training
  suggestion and readiness agree.

## 1.0.38
- **Weekly AI summary.** Once a week, on the day and hour you choose under
  Configure > AI (default Sunday 19:00), the AI model you picked for the
  daily insight reviews the whole training week: every workout, the volume
  against last week and the 4-week average, the nights against your
  baselines, readiness and the daily steps and active calories day by day
  (read back from the long-term statistics, no extra Suunto requests), new
  best efforts, the load at the end of the week and the patterns from your
  own history. Same four sections as the daily insight (training, sleep,
  recovery, activity) plus a plan for the coming week. New entities while
  the AI is set up: **Weekly AI summary** sensor, **Generate weekly AI
  summary** button (the seven days ending today) and **Automatic weekly AI
  summary** switch. A summary missed because Home Assistant was off runs
  within 24 hours after it starts. New `suunto_app_ai_weekly_summary` event
  and an **AI Weekly Summary Report** blueprint (9 now). Assist's insights
  tool sees the last weekly summary too ("how was my week?").
- **Language of the AI.** Configure > AI has a "Language" choice:
  Automatic or one of the 8 languages. Automatic keeps the old behaviour and
  follows Home Assistant's server language (Settings > System > General),
  not the language of your user profile. The labels in the AI events follow
  it too.
- **A clear hint when the AI runs out of room.** When the provider stops
  because the answer hit its output limit (Claude: "reached the output token
  limit"), the error on the AI sensors and in the toast now says what to
  change: raise the maximum tokens in the AI Task entity's settings (about
  8000) or turn thinking off.
- **Workouts and nights that synced while Home Assistant was off are
  announced.** The workouts and the night already announced were kept in
  memory only, so after a restart the first update quietly marked
  everything as seen: a workout that synced while Home Assistant was off
  never fired `suunto_app_new_workout`, and that morning's
  `suunto_app_woke_up` (and the AI insight it starts) waited for the
  fallback hour. They are now kept in the integration's history store.
  Events found while Home Assistant is still starting are held until it has
  started (automations armed) and then fired in order; they are saved too,
  so a reload or a restart in between does not lose them. The very first
  update after installing (or upgrading to this version) still only records
  what is there.
- **Event entities.** *Workout* (new workout), *Morning* (woke up) and,
  while the AI is set up, *AI report* (daily insight / weekly summary)
  mirror the bus events, so an automation can be built from the UI and
  every one lands in the logbook. The bus events are unchanged.
- **Icons that follow the state.** Every icon now comes from the
  integration's `icons.json`, and some change with the state: Training
  suggestion (sofa, walk, run, sprint), HRV status, Readiness (gauge filling
  up), Recovery balance (battery level), Stress state (one icon per state),
  Current streak (a flame that goes out at 0), Days since last workout,
  Last feeling (from a sad to a happy face), achievements, and the binary
  sensors.
- **Fix: blueprints could not be saved from the automation editor.** Six
  blueprints put the notification action in a way Home Assistant refuses:
  the editor stores an action input as a list, and the blueprint placed that
  list inside its own action list, so saving failed with "Message
  malformed: expected dictionary at 'actions[1]'". The action is now
  wrapped in a `sequence`. Re-import the blueprints (or update them in
  Settings > Blueprints) to get the fix.

## 1.0.37
- **Fix: sleep counted many times over (#5, likely also #3).** On some
  watches the Suunto export returns the same night again after every watch
  sync, as a growing copy with the same `sleepId` and start time. All the
  copies were added up, so an 8 h 14 min night read as 129.5 h, and deep,
  light, REM and nap times were inflated the same way. Now only the longest
  (final) copy of each sleep piece counts. This also fixes the sleep
  statistics, readiness, the HRV and resting HR baselines and the sleep
  regularity patterns, which were built from the same data. Real separate
  pieces of one night (after waking up) are still added together, as
  before. Thanks to @CarlossRecio for finding the cause.
- **Last watch sync** (`last_sync`): the time of the newest data from your
  watch, with `hours_ago` and `stale`. When nothing new has arrived for 24
  hours, a notice appears in Settings > Repairs ("Suunto watch has not
  synced"); it clears itself after the next sync. Until now a watch left
  unsynced made every sensor quietly show old numbers.
- **Stress today** (`stress_today`): minutes spent recovering, active,
  inactive and stressed today (the four states of the Suunto app's
  "Resources" chart), from the 30-minute stress samples. The state is the
  stressed minutes; all four are attributes, plus yesterday's complete day.
  The existing Stress state sensor gets a `state_name` attribute (1
  recovering, 2 active, 3 inactive, 4 stressed), mapped from live data.
- **Heat and cold in "What works for you"** (`personal_insights`): compares
  your speed per heartbeat (metres per beat) in one sport in heat (25°C and
  above) or cold (5°C and below) against mild weather, e.g. "In heat (25°C
  and above, Cycling), your efficiency is 12% lower (2.78 m/beat vs 3.17
  m/beat)". It uses the weather already stored with each outdoor workout and
  the same thresholds as the sleep patterns, so a weak or noisy difference
  never shows. Up to 7 findings now (one per condition).
- Assist (the "Suunto" tools) and the AI daily insight also get the stress
  minutes and the last sync time; the AI now sees the stress state by name
  instead of a bare number.

## 1.0.36
- **Ask Assist about your training.** A "Suunto" tool set (LLM API) that a
  conversation agent (Gemini, OpenAI, Claude, Ollama...) turns on next to
  *Assist* in its options. Ask by voice or in the chat: *"How did I sleep?"*,
  *"Can I train hard today?"*, *"How far did I ride this month?"*, *"What is
  my best 5K?"*. Eight read-only tools: readiness, sleep, workouts (by date
  range and sport, with lap splits for the newest one), training load with a
  week-by-week table, today's steps and calories against your goals, totals
  (week, month, year, lifetime, commutes, gear), records and best efforts,
  and your personal patterns plus today's AI insight. Answers come from data
  already downloaded, so a question adds no Suunto requests.
- **No AI insight from a sleep fragment when you sleep in.** The watch can
  sync a first 15-minute piece of the night and then nothing until you get
  up. If that was after the fallback hour (10:00 by default), the analysis
  ran anyway and judged the whole night by that piece ("0.3 h of sleep, very
  low HRV"). Now the fallback hour waits while last night is still in
  progress and runs once you are up and the full night has synced, at most
  3 hours later. A morning with no new night at all still runs at the
  fallback hour, as before.
- When the analysis does have to run on a partial night, the AI is told not
  to judge that fragment's HRV, heart rate, quality or SpO2 either, not just
  its length.

## 1.0.35
- **New README.** An animated banner, a new trailer and 3-minute tour, a
  stats strip, the features at a glance, the daily AI insight and a wall of
  the companion cards. The long reference sections moved to the wiki, which
  gains a Blueprints page with import buttons. No code changes.

## 1.0.34
- **No more early-morning AI insight after a brief wake-up.** A night used to
  count as finished as soon as a sleep fragment ended after 4 a.m., so waking
  for a moment at 4:17 and syncing fired the woke-up event and the AI insight
  on half a night. Now the watch must also have recorded at least 200 steps
  after the wake time. The step data is already downloaded for the
  statistics, so there are no extra requests. Until you have walked a bit,
  the night waits; the AI fallback hour still covers a morning without steps.
- **Fix: long attribute lists were saved to the database after all.** The
  route of the last workout and the form forecast series were meant to stay
  out of the recorder, but the setting never took effect, so every update
  stored the full GPS track. Now it works, and the other long lists only a
  card reads are kept out too: the recent workouts list, lifetime per
  activity, lap splits, the decoupling history and the personal insights.
  The entities and their states are unchanged; only their history gets
  smaller from now on.
- **Fix: the hourly steps and energy statistics slowly lost steps.** The
  statistics window started exactly 5 days before each update, in the middle
  of an hour, so its oldest hour only held part of that hour's steps and
  overwrote the full count every cycle. The running sums sank a little every
  hour (seen live: hundreds of steps a day), and the oldest hour of HR,
  recovery balance and stress lost samples. The window now starts on a full
  hour. Steps already lost this way are not restored.
- **Fix: this year's totals could break their long-term statistics.** If the
  history scan for the current year failed (the Suunto backend throws the
  odd error), the year totals were counted from the last 90 days only.
  Because they only ever grow, Home Assistant read that drop as a meter
  reset. Now the year sensors stay unknown until the scan succeeds, and it
  is retried every cycle.
- **Fix: best efforts and the decoupling trend survived no restart.** They
  can only be built going forward, so a restart lost them. They are now
  kept on disk.
- **Faster restarts, far fewer requests.** Records, VO2max and this year's
  totals used to need up to three deep history scans on every restart. Now
  one scan feeds all three, its result is kept on disk, and it is redone
  only once a week (and at New Year) to pick up workouts deleted in the
  app. A restart with stored data makes no deep scan at all. Live and
  history data are now fetched side by side at startup.
- **Far fewer database writes for the long-term statistics.** Every hour the
  whole rolling window (5 days of hourly HR and steps, 60 nights of sleep,
  60 days of training load) used to be written again, about 1300 rows an
  hour. Now only rows that actually changed are written, about 2 per
  statistic an hour; the full backfill still runs once after each restart.
- Removing the integration now also deletes its stored files.

## 1.0.33
- No functional changes. CI now runs the HACS validation with every check
  enabled (brands included), ahead of the submission to the default HACS store.

## 1.0.32
- **Four new sensors about patterns in your own history**, all computed from
  data the integration already downloads (no extra requests):
  - **Sleep regularity**: the Sleep Regularity Index over the last four weeks,
    with average bed and wake times and their spread.
  - **Social jetlag**: how much later you sleep on Friday and Saturday nights.
  - **Aerobic decoupling**: heart-rate drift against speed in the newest
    workout of 40+ minutes, with a short per-workout trend.
  - **Personal insights**: the clearest differences in HRV, resting HR and
    sleep length after late workouts, training days, hard days, early
    bedtimes and weekend nights, one finding per kind of night, as sentences
    in your Home Assistant language (full sentences in English and Polish, a
    short form in the others).
- The AI daily insight now also receives these patterns as context.
- **New Sync now button.** It fetches everything from Suunto right away
  (activity, sleep, recovery, workouts and stats) instead of waiting for the
  next poll, with the stored session, so no new login email. It cannot reach
  the watch itself: the watch has to sync with the Suunto app first. A press
  while a sync is still running is ignored, and a failed sync shows an error.
  If the full night arrives with it, the woke-up event and the AI insight
  follow as usual.
- Names in all 8 languages. 100 -> 104 sensors.

## 1.0.31
- **Fix: the woke-up event and the AI insight no longer fire in the middle of
  the night.** The watch also syncs while you sleep, so the first part of a
  night could reach Home Assistant at 2 a.m. and was taken as "you woke up":
  `suunto_app_woke_up` fired and the AI insight ran on 1.5 hours of sleep. A
  night now counts only once its last part ends at 4:00 or later; until then
  the integration waits for the sync that brings the rest. A genuine wake-up
  before 4:00 is still covered by the AI insight's fallback hour.
- If the AI insight already ran on an unfinished night (for example at the
  fallback hour), it runs once more when the full night arrives, and the model
  is told when the night it sees is still incomplete.

## 1.0.30
- **AI daily insight (optional).** Once a day an AI model of your choice reads
  your sleep, recovery and training data and writes a review: a headline, an
  overall status for the day (`good` / `ok` / `caution` / `rest`), four
  sections (sleep, health and recovery, training, daily activity) of two
  paragraphs each with their own status, advice, and a warning only when
  something needs attention. It uses Home Assistant's AI Task (2025.8+), so no
  API key is stored here: set up Gemini, OpenAI, Anthropic, Ollama or any other
  AI Task provider, then pick it under Configure -> AI daily insight, with your
  own notes for the model and a fallback hour.
- It runs after the morning watch sync brings in last night's sleep, or at the
  fallback hour if no night arrived, and once more if the night shows up
  later; a failed run is retried at most 3 times a day. The result is stored,
  so a restart never pays for the same analysis twice. The answer is in your
  Home Assistant language, with the number format of that language.
- The activity section judges yesterday's complete day (today's figures go in
  only as "so far"), and the AI is told how much of each day's active calories
  came from workouts. Yesterday's totals come from the 24/7 data already
  fetched. Only already-computed metrics are sent (about 1-3k tokens); no
  extra Suunto requests.
- **New entities** (only while the AI insight is turned on): the *AI insight*
  sensor (headline as state; `status`, `sections`, `advice`, `warning`,
  `generated_at`, `paused` and more as attributes, long text kept out of the
  recorder), a *Generate AI insight* button, and an **Automatic AI insight
  switch** that pauses every automatic run so nothing is spent.
- **New `suunto_app_ai_insight` event** after every successful run, with the
  whole review plus section and status names in your Home Assistant language.
- **New AI Insight Report blueprint** that sends the review the moment it is
  generated: short (headline, section statuses, warning, advice) or full, for
  the sections and day statuses you pick.
- [Suunto Cards](https://github.com/MichalZaniewicz/ha-suunto-cards) 0.20.0
  adds an AI Insight card with one tab per section.

## 1.0.29
- **Commute sensors.** `commute_month` and `commute_year`: distance on the
  workouts Suunto tagged as a commute, with rides, days, average duration and
  the fuel, money and CO2 the car would have cost in attributes. Fuel
  consumption and price are set under Configure.
- **Gear tracking.** Add a chain, tyres, shoes or anything else under
  Configure; each becomes a distance sensor counting one sport's kilometres
  from then on, with a service interval, `remaining_km` and `service_due`.
  "Mark as serviced" resets it.
- **Form forecast sensor.** Form (TSB) tomorrow if you rest today, plus when
  form would peak, how high, the weekly load that holds fitness steady, and a
  28-day rest projection for charts.
- **Daily brief sensor.** One sentence for today in your Home Assistant
  language, built from sleep, HRV, readiness, form and the training suggestion.
- **New `suunto_app_woke_up` event** when a new sleep night first arrives,
  with sleep hours, HRV status and readiness.
- **Three new blueprints:** Good Morning Routine, After a Long Workout, Gear
  Service Reminder.
- **Your Suunto app goals are now exposed.** `daily_steps` and `daily_energy`
  carry a `goal` attribute (the step and active-calorie targets set in the
  Suunto app), and the BMR sensor carries `goal_weekly_training_hours` and
  `goal_sleep_hours`. From the profile already fetched once a day, no extra
  request. Goal cards can follow the app instead of a number typed into them.
- The commute sensors also report the `fuel_l_per_100km` and
  `fuel_price_per_litre` their savings were computed with.
- The Configure screen is now a menu (intervals and fuel figures, gear).
  100 sensors now (was 96), plus one per piece of gear. No extra API calls.

## 1.0.28
- **New `daily_total_energy` and `bmr` sensors.** `daily_energy` has always
  been ACTIVE energy, which is why it read far below the "calories" figure in
  the Suunto app. That figure is active energy plus your basal metabolic rate
  accrued so far today, and it is now its own sensor. BMR comes from the weight,
  height, age and sex in your Suunto profile with the Mifflin-St Jeor formula
  (matches the app to within 1 kcal on a real account); the inputs are in the
  BMR sensor's attributes. The profile is fetched once a day, one extra request.
  96 sensors now (was 94).
- **Current heart rate no longer drops to unknown.** The newest 10-min
  record often carries no heart rate (always during a workout, sometimes at
  the end of a sync). The sensor now shows the newest reading that has one,
  if it is at most 60 min behind the newest record, with a new `measured_at`
  attribute.
- **Sleep and recovery survive a flaky cycle.** The 24/7 backend occasionally
  answers with a transient error. Sleep and recovery now hold the last good
  data through it (workouts already did), instead of every sleep, recovery and
  readiness sensor going unknown for an hour.
- **Readiness no longer scores today on an old night.** When last night's
  sleep is missing (watch not worn, wrong watch clock, not synced by noon),
  readiness uses recovery balance alone, and the unusual-recovery sensor reads
  unknown instead of judging an old night. New attributes: `sleep_night` /
  `sleep_stale` on readiness, `night` / `stale` on sleep duration.
- **Workouts without heart rate.** Flagged with `has_hr: false` on the TSS,
  recovery time and recovery-until sensors. For such a workout Suunto can
  report exactly 5 days of recovery, which looks like a cap rather than a
  verdict (seen on a 7.5 h hike, which kept `is_recovering` on for 5 days); the
  watch's own summary value is used instead, and the original is kept in
  `reported_recovery_time_hours`.

## 1.0.27
- **New `weekly_steps` sensor.** Rolling 7-day step total, alongside the
  existing weekly distance/time sensors - read back from the hourly step
  statistics rather than the workout list, since steps come from the 24/7
  stream, not workouts.
- **New `current_streak` sensor.** How many days in a row you've trained
  right now - resets to 0 the moment a day is skipped. A different question
  from `training_records`' all-time longest-streak-ever, which only ever
  improves.
- **VO2max, estimated VO2max and fitness age are now also imported as daily
  long-term statistics** (`suunto_app:vo2max`, `:estimated_vo2max`,
  `:fitness_age`), alongside the existing CTL/ATL/TSB and PTE/EPOC trends -
  sparse (Suunto only computes these from runs/walks), but chartable over
  time instead of only visible as the live sensors' held state. No new
  sensor entity.
- **Two small attribute additions, both free (already-fetched data):** the
  last-workout TSS sensor now carries a `tss_met` attribute (Suunto's
  MET-based TSS, alongside the HR-based one that's already the sensor's
  state) when Suunto computed one; the workout-type sensor now carries an
  `is_manually_added` attribute (whether the workout was typed in rather
  than synced from the watch).
  94 sensors now (was 92).

## 1.0.26
- **`cadence_spm` and `stride_length_m` added to the Recent workouts sensor's
  per-workout attributes** - the same running-dynamics figures already
  computed for the Cadence/Stride sensors, present only for foot-based
  activities. Powers a Running Dynamics trend card in the companion
  [ha-suunto-cards](https://github.com/MichalZaniewicz/ha-suunto-cards)
  repo; zero extra API calls, no new sensor.

## 1.0.25
- **Five new "this year" sensors**: `year_distance`, `year_time`, `year_energy`,
  `year_workouts`, `year_active_days` - the same totals as the existing
  lifetime sensors, scoped to the current calendar year instead of your whole
  history. A running "year in review" that resets on January 1st.
  `year_workouts` also carries the year's single most-common activity in its
  attributes (name, workout count, and % of this year's workouts). Like
  `training_records_year`, a year doesn't fit inside the normal 90-day fetch
  window, so this seeds itself with a one-off deep scan the first time it
  runs each year - zero extra API calls beyond that.
- **Five more "this month" sensors**: `month_distance`, `month_time`,
  `month_energy`, `month_workouts`, `month_active_days` - the same shape as
  the yearly ones above, scoped to the current calendar month. No seeding
  needed (a month always fits inside the normal fetch window), so it's
  always exactly in sync.
- **New `best_efforts` sensor.** Your fastest continuous effort for 1K, 5K,
  10K, half marathon and marathon, computed from the same detailed GPS/pace
  data already fetched for the route and lap sensors - foot-based activities
  only. State is how many distances have a recorded best so far (0-5); each
  one's time and the workout it happened in ride in attributes. Unlike every
  other PR sensor, this is tracked **from this update onward only** - a
  best effort needs a per-workout detail fetch, so scanning your whole
  history would cost one extra API call per past running workout instead of
  the zero every other feature in this integration manages.
  92 sensors now (was 81).

## 1.0.24
- **New `training_records_year` sensor.** The same personal-records shape as
  `training_records` / `training_records_month` - longest streak, fastest
  pace, biggest climb, longest and farthest single workout, highest
  single-session TSS - scoped to the current calendar year, a running
  "training year in review". Resets on January 1st; like the all-time sensor
  (and unlike the monthly one), it needs its own one-off deep history scan to
  pick up January's workouts once they've aged out of the normal 90-day fetch
  window.
- **`route` attribute on `last_workout_location`.** The last workout's full
  GPS track with per-point speed, from the same `/data` fetch already used
  for HR samples and lap splits, downsampled to at most 300 points and
  exposed as `[[lat, lon, speed_kmh], ...]` for a future custom route card
  that colors the track by pace. Deliberately excluded from the recorder
  (only the live state matters here), so it won't bloat your history
  database. Absent on indoor workouts with no GPS track, same as
  `latitude`/`longitude`.

## 1.0.23
- **Fixed a crash that could leave every entity showing "unknown" after
  updating to 1.0.22.** The device-registry fix in 1.0.22 switched to
  `async_get_device_by_identifier`, an API that only exists from Home
  Assistant 2026.8.0 onward. On any older core, calling it raised an
  `AttributeError` - and since it runs on essentially every startup for any
  account with gear-tagged workout history, it took the entire daily
  coordinator down with it (everything except `current_hr`, `daily_steps`
  and `daily_energy`, which live on the separate fast coordinator).
  Reported as GitHub #4. Now falls back to the older (deprecated but still
  functional) `async_get_device` when the newer method isn't available, so
  the integration works correctly across the whole HA range it always
  supported.

## 1.0.22
- **New `training_records_month` sensor.** The same personal-records shape as
  `training_records` - longest streak, fastest pace, biggest climb, longest
  and farthest single workout, highest single-session TSS - but scoped to the
  current calendar month instead of your whole history. Quietly resets on the
  1st; no deep scan needed since a month always fits inside the normal 90-day
  fetch window, so it's recomputed fresh every cycle. Zero extra API calls.
- **Cadence now carries a `cadence_spm` attribute** on foot-based activities
  (running, walking, trekking, ...). Suunto's own `cadence` is cycles/min for
  every sport, which reads oddly for a runner expecting steps/min - the fix
  adds the steps/min equivalent as an attribute rather than changing the
  sensor's own unit, so nobody's existing history gets rewritten.
- **Fixed a device-registry deprecation warning**, caught by live testing:
  `device_registry.async_get_device` is deprecated upstream (removal in HA
  2027.8.0) in favor of `async_get_device_by_identifier`, which the
  integration now uses when it detects a watch-model change. No user-visible
  behavior change - the watch model still syncs to the device card exactly
  as before.

## 1.0.21
- **Fix: `recent_workouts` held only your last 15 workouts**, which undercounted
  anyone training more than ~2-3x/week - the companion cards repo's Activity
  Calendar card (6 weeks) and Recent Workouts card both looked more empty than
  they should have, since older workouts had already fallen out of that window.
  Raised to 60. Zero extra API calls - it was already slicing the same 90-day
  window the training-load model uses, just too short.

## 1.0.20
- **New `training_records` sensor.** State is your longest-ever workout
  streak (consecutive days); attributes carry four more all-time personal
  records - fastest pace, biggest single-workout climb, longest single
  workout, farthest single workout, and highest single-session TSS - each
  with the workout it happened in. Seeded once via a deep history scan (the
  same technique the VO2max sensor already uses), then held in memory and
  only ever improved from there, so these are true lifetime bests, not
  bounded to the normal 90-day fetch window. Built for the upcoming
  achievement-style cards in the companion [Suunto Cards](https://github.com/MichalZaniewicz/ha-suunto-cards)
  repo, but useful on its own.

## 1.0.19
- **New `days_since_last_workout` sensor.** Whole days since your last workout
  started (0 = today) - a simple rest-day counter, handy as an automation
  trigger ("remind me after 3 days off"). Computed fresh each cycle from data
  already fetched - no extra API calls.
- **New "Unusual Recovery Alert" automation blueprint**, alongside the
  existing 3 - runs your chosen action the moment `unusual_recovery` turns on.
- **New `training_suggestion` sensor.** A rest/easy/moderate/hard read on
  today's effort, derived from your existing Form (TSB) and ACWR - a spiking
  ACWR (>1.5, the same elevated-injury-risk threshold the ACWR sensor already
  documents) always suggests rest, regardless of how fresh your form looks.
  No extra API calls - reuses the training-load numbers already computed.
- **New `unusual_recovery` binary sensor.** On when your resting heart rate is
  elevated *and* your HRV is suppressed at the same time, both versus your own
  sleep-night baseline - either signal alone is noisy, but both moving the
  wrong way together is a commonly used early signal of illness or
  overreaching (not a diagnosis). Stays `unknown` until there is enough sleep
  history for a real baseline, rather than reading as a false "fine".
- **Automation blueprints.** Three ready-to-import blueprints under
  `blueprints/automation/suunto_app/`: a new-workout push notification, a
  low-readiness alert, and a weekly training digest. See the README for the
  one-click import badges.

## 1.0.18
- **Time in HR zone 0.** The five zone sensors (1-5) now have a sixth
  sibling, `last_zone0` - time spent below zone 1, too easy to register in
  any real zone. Same `lower_limit_bpm`/`upper_limit_bpm` attribute pattern
  as the others, though most watches don't report a numeric split between
  zones 0 and 1 specifically, so zone 0 usually has no bpm range of its own
  even though its duration is always there.
- **New `last_workout_laps` sensor.** State is how many laps your last
  workout has; each lap in the `laps` attribute carries its own duration,
  distance and pace. Reuses the same `workouts/{key}/data` fetch already
  made for the dense heart-rate statistics - no extra requests.
- **Peak Training Effect and peak EPOC as daily long-term statistics**
  (`suunto_app:pte`, `suunto_app:epoc`), alongside the existing CTL/ATL/TSB
  trend - so a session's training impact gets the same backfilled history
  view the load metrics already have, instead of only ever showing the last
  workout's value. On a day with more than one workout, the day's MAX is
  used (the hardest session of the day).

## 1.0.17
- **7 more languages.** Every sensor/binary sensor/calendar name and the
  config/options flow text now has Polish, German, Portuguese, French,
  Spanish, Italian and Dutch translations, alongside the existing English -
  Home Assistant picks the right one automatically based on your HA
  language. Display names only; `entity_id`s are unchanged.
- **New companion repo: [Suunto Cards](https://github.com/MichalZaniewicz/ha-suunto-cards).**
  7 purpose-built Lovelace cards (last workout, HR zones, sleep & readiness,
  recovery, training load, week & lifetime stats, today) instead of wiring
  this integration's 74 sensors into generic entity/gauge cards by hand.
  Zero-config for one Suunto account, themes with your HA theme, and comes
  with the same 8 languages as above. Separate HACS repo (category
  Dashboard) - install it alongside this integration.

  ![Suunto Cards preview](https://raw.githubusercontent.com/MichalZaniewicz/ha-suunto-cards/master/docs/screenshots/cards-overview-dark.png)

## 1.0.16
- **Watch model on the device card.** The Suunto device now shows your actual
  watch (e.g. "Suunto 9 Peak Pro") instead of the generic "Suunto App
  (unofficial)", read from your most recent workout's recorded gear. Updates
  itself if it wasn't known yet (a brand-new account) or you switch watches.
- **New `last_workout_weather` sensor.** On-site temperature (°C) as the
  state; humidity, wind speed/direction and a decoded condition (e.g.
  "Scattered clouds") in the attributes. Outdoor workouts only.
- **New `last_workout_achievements` sensor.** State is the number of route
  achievements ("Fastest time on this route", ...) the workout earned (0 on
  most); the raw list and the workout's route ranking are in the attributes.
- **New `nap_duration` sensor.** Night sleep (`sleep_duration` and the other
  `sleep_*` sensors) deliberately excludes naps so a daytime nap never inflates
  a night's numbers - that filter stays. Naps are now tracked on their own
  instead of simply being dropped: the new sensor shows the most recent day's
  total nap time (minutes), with `nap_count` and `date` attributes, since naps
  are irregular and the value can be several days old.
- **Diagnostics support.** Settings → Devices & Services → the Suunto entry's
  ⋮ menu → *Download diagnostics* now works, giving a redacted JSON dump of the
  integration's state (email, session token and GPS start coordinates
  stripped) - including the raw 24/7 sleep export, to make bug reports about
  sleep/nap bucketing reproducible without needing the reporter's account.

## 1.0.15
- **Heart-rate zone thresholds.** Each *time in HR zone* sensor now carries that
  zone's bpm range in its `lower_limit_bpm` / `upper_limit_bpm` attributes, read
  from the workout's `IntensityExtension`. Until now the integration reported how
  long you spent in zone 3 without ever saying what zone 3 was. Suunto sends no
  lower limit for zone 1 (it is simply everything below zone 2), so that zone
  shows an upper bound alone rather than an invented floor, and the top of zone 5
  comes from your max heart rate.
- **Three new sensors:** `last_epoc` (peak EPOC, the oxygen debt the session
  built up - Peak Training Effect is derived from it), `last_feeling` (your own
  1-5 rating, present only when you set it on the watch) and `last_workout_tags`
  (how Suunto itself classifies the session - commute, strength, long aerobic
  base and so on; the raw list is in the `tags` attribute).
- **Two binary sensors:** *Recovering* (on while the recovery countdown from the
  last workout is still running) and *Workout today*. Both flip on their own
  clock, so they change the moment the countdown ends or the day rolls over
  instead of waiting for the next poll.
- **`suunto_app_new_workout` event** on the Home Assistant bus, so automations
  can react to a finished workout without watching a sensor for changes. It
  carries the activity, start time, duration, distance, average and max heart
  rate, TSS, PTE, recovery time and tags. The first poll after a restart only
  takes stock of what already exists, and a workout that surfaces late (more than
  7 days after it happened) is recorded silently - your history is never replayed
  as a burst of events, and neither is a flaky fetch mistaken for an empty
  account.
- Faster: an unchanged workout is normalized once instead of on every hourly
  cycle (the whole 90-day window used to be reprocessed each time), and the
  workouts calendar builds its events once per update rather than on every card
  query.
  As with the previous release, none of the new data costs an extra API call -
  every field was already in the workout response.

## 1.0.14
- Fixed: the long-term statistics import now declares `unit_class`, which
  **Home Assistant 2026.11 will require**. Until then HA derives one and logs a
  deprecation warning; without this the whole statistics import (heart rate,
  steps, energy, sleep, training load) would stop working on that release. The
  value is derived exactly the way the recorder derives it today, so no existing
  statistic changes class and history stays continuous.
- **Peak Training Effect** sensor (`last_pte`) - Suunto's own 1..5 rating of how
  hard the last session hit you, read from the workout's `SummaryExtension`.
- **Descent, climb/descend times and altitude range** for the last workout:
  `last_descent`, `last_ascent_time`, `last_descent_time`, `last_min_altitude`
  and `last_max_altitude`. Indoor sessions carry no barometer data, so the
  altitude pair stays unknown there rather than reporting sea level; a flat
  outdoor workout correctly reads 0 m of descent. Note that `minAltitude` /
  `maxAltitude` arrive in **decimetres** (unlike ascent and descent, which are
  metres) and are converted - verified against the per-point altitude track,
  where the ratio is exactly 10 from a 120 m city commute to a 2656 m alpine
  hike.
  None of the above costs an extra API call - the fields were already in the
  workout response.
- Fixed: **daily energy was about 4.19x too high**. `energyConsumption` from the
  24/7 stream is in joules, not calories, and was being divided by 1000 instead
  of 4186.8. Corrected in the live sensor and in the hourly statistics import.
  Values drop accordingly after this update; existing history is not rewritten.
- Fixed: **daily steps and energy no longer inflate the long-term statistics**.
  Both are `TOTAL_INCREASING`, so Home Assistant read any dip in the
  eventually-consistent Suunto export as a meter reset and added the next full
  reading to the running total. The coordinator now clamps a dip to the highest
  value already seen for that local date, and starts a fresh cycle on a new date.

## 1.0.13
- **VO2max, estimated VO2max and fitness age** sensors, read from the watch's own
  `FitnessExtension` (no extra API calls - the data was already in the workout
  response). Suunto computes these from **runs and walks only**, so each sensor
  holds its last reading and carries `measured_at` / `measured_from` attributes
  showing when and from which activity it was taken. If the normal 90-day window
  has no such workout, a one-off deeper history scan seeds them.
- Fixed: `strings.json` was missing the `wake_time` and `workouts_recent` entries
  that `translations/en.json` already had.

## 1.0.12
- **Workout start location** - a new `last_workout_location` sensor exposing the
  last workout's start latitude/longitude (decoded from the GPS track) as
  attributes, so it can be plotted directly on a Map card. Indoor workouts with
  no GPS show as unknown. Start coordinates (`start_lat`/`start_lon`) are also on
  every entry of the Recent workouts sensor attributes.
- **Recovered-at** sensor (`recovery_until`) - a timestamp for when the last
  workout's recovery countdown finishes (workout end + recovery time).
- **Lifetime by activity** sensor - lifetime totals split per sport
  (distance/time/count/energy for each activity type) in the sensor's attributes.

## 1.0.11
- **Workouts calendar** - a `calendar` entity exposing every past workout as a
  browsable event (activity, distance, duration / HR / TSS).
- **Recent workouts** sensor - the last 15 sessions in its attributes for a
  list/table card.
- Activity-type names mapped: Walking, Soccer, Volleyball, Trekking, Kayaking
  (previously shown as "Activity N").
- README documents the calendar / recent list with a screenshot.

## 1.0.10
- Docs only: example dashboard + long-term statistics screenshots in the README;
  removed the developer-facing "Verification status" section.

## 1.0.9
- Sleep **wake-up time** sensor (derived as the end of the last sleep fragment;
  the API has no explicit wake field).
- Statistics import now declares `mean_type` (fixes the Home Assistant 2026.11
  deprecation), with a fallback to `has_mean` on cores older than 2024.12.

## 1.0.8
- Hourly statistics backfill extended to **sleep** (duration / HRV / resting HR /
  quality / SpO₂), **Readiness** and the **CTL/ATL/TSB** trend.
- Backfill window widened to 5 days; workout heart-rate samples cached;
  cumulative-sum base read made gap-tolerant.

## 1.0.7
- **Hourly long-term statistics** for fast-changing metrics (heart rate, steps,
  energy, recovery), with dense workout heart-rate folded into the HR series so an
  intraday curve backfills retroactively after a late sync.
- Fixed the 7-day sensors' "notch" caused by the eventually-consistent workouts
  list (per-key cache with a grace window).

## 1.0.6
- Stride length only for foot-based activities.

## 1.0.5
- Workout HR zones; recovery shows `0` instead of `unknown`.

## 1.0.4
- Per-sensor display precision (no more long floating-point artifacts).

## 1.0.3
- Inline brand icons so the integration-page icon shows (HA 2026.3+).

## 1.0.0 - 1.0.2
- Initial releases: email/password login via the Sports Tracker backend;
  sleep / recovery / 24-7 activity / workout sensors; lifetime stats; derived
  training-load (CTL/ATL/TSB, ACWR) and recovery (HRV/RHR baselines, Readiness)
  metrics; brand assets.
