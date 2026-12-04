# Daily MATRIGS check

Use the station's Python 3.10+ virtual environment with paho-mqtt 2.x, pandas and networkx. The plan builder uses the existing mosquitto_sub executable. Install the dependencies with `pip install -r requirements.txt`. Run commands from the repository root during a station test window with the VNA available for exclusive use.

## Preview the station plan

```bash
python daily.py plan --output data/daily-plan.json
```

Every weekly or browser measurement run reads the device inventory and advertised bands from MQTT and downloads the current station diagram. A full check builds the route catalog from these inputs and optimizes the visit order against comparable operational history. Each run archives the plan it actually uses. If discovery fails, the runner reports the error before issuing relay commands. The preview command above builds a snapshot without starting a measurement.

For each endpoint, input and band, route through `BPF-TX-B-BYPASS` whenever the wiring permits. This includes the first LOAD-2KA reference. Among bypass routes the planner accounts for device coverage, exact-route history and relay changes. If a bypass branch is occupied, the runner tries the other available bypass branches first. Devices reachable exclusively on another branch still receive coverage. SWR trends and diagnostic repeats use the physical path on which the original reading was taken.

The retained antenna inventory at `matrigs/0/dt/ANTENNA/d/<UID>` advertises the supported bands in `bands`. The station diagram also lists them in the antenna object's `BANDS` attribute. The matrix tooltip and device report show the inventory bands, including bands without an archived measurement. The route selector shows the paths the VNA can use on each band.

| Stage | Weekly and Measure all procedure |
| --- | --- |
| Load reference | Start at LOAD-2KA, normally at the 20 m midpoint. A repeatable high reading triggers a comparison over a different path where available. |
| Antennas | Sweep each reachable antenna on every supported HF band. Choose one primary route per antenna and band. Use the 50-point grid from 1 kHz inside the band edges. A1-80 uses the 36 supported points. |
| Terminated switch inputs | Test each reachable VNA-facing input of each physical `2x1` with one spot at 14,100 kHz (20 m). Confirm both branches are deselected before acquiring a reading. The plan lists inputs without a route at this frequency. |
| Passthrough coverage | Prefer routes crossing additional physical devices. Use supplementary routes to the load or a terminated input when further coverage is available. |
| Unavailable paths | Try available alternatives to the same endpoint on the same band. Track outstanding endpoint-band measurements separately from physical devices crossed. A successful sweep on one band leaves a failed sweep on another band outstanding. |

Coverage applies to the selected signal path and frequency. The virtual AB-B3-VNA receives its routing command and contributes no physical coverage. Single-route RF evidence includes the devices, cables, contacts and endpoint.

MATRiGS type and port direction determine termination eligibility. Physical `2x1` ports 1 and 2 expose the termination when approached from the input in the inactive state. `1x2` and `RXTX2x1` switches serve as passthrough devices. Manual tests and diagnostic controls ending at a terminated switch input also use 14,100 kHz. At other frequencies, isolation can use the reference load or a comparable antenna route.

## Run and inspect

Open [the station overview](http://10.0.10.9:8765/) to see the last full check. **Measure all** runs the same device coverage procedure as the weekly CLI. The overview counts physical devices covered and identifies unchecked devices and repeatable RF faults. The page shows progress across browsers and archives the run in `data/daily/`. A partial run keeps its coverage count. Important findings are grouped by cause, and busy routes appear as skipped. Expand a warning to see its evidence or recheck a single route at the indicated frequency.

The device matrix shows the last full check. By default it lists devices with a VNA route. Check **Show devices with no VNA route** to include the others. Hover or focus an endpoint dot for its status and latest recorded SWR, UTC time, frequency and graph. A gray dot identifies the specific device that reported `MODE OFFLINE` during that check. Click **Offline** in the legend to filter the matrix. For passthrough devices, green means no fault identified. Red means a named controller fault or route isolation narrowed the RF suspects to one device. The device report labels route readings with the actual endpoint. A shared flagged route alone leaves a passthrough device green.

The matrix shows **Measurement endpoints** first and **Passthrough devices** in a separate section below. Each heading counts the devices currently visible in that section. Sorting applies within each section and defaults to type, then color. **Passthrough, faults first** shows just the passthrough section. The browser remembers the selected sort and color order.

Hover or focus a multiband antenna to see one plot per configured band. Each plot uses that band’s latest complete sweep on the requested frequency grid, with a ±20% band and earlier readings from the same route. A band with only spot readings shows the latest spot and its history at that frequency. A newer partial sweep shows its date and missing frequencies alongside the last complete curve. Bands without readings are labeled. The SWR and time at the top always describe the antenna’s latest reading, including spot checks.

Open a dot to see its most recently measured route. For sweeps, the line shows the latest SWR by frequency and the shaded band spans ±20% of that line. Dots show up to eight earlier comparable acquisitions on the same path and band. For a spot reading, the graph shows history at that exact frequency over time. A through-path reading includes the rest of the path and its endpoint. The route selector gives access to other ports and bands.

Choose **Test this device** for a spot or sweep on a bypass-preferred path for the selected endpoint and port. Use **Recheck this exact route** to repeat the specific chain you inspected. **Preview test** checks the settings and **Measure now** starts the measurement. The result shows the UTC time, SWR, R and X.

The service runs with `python manual_web.py serve` in the station virtual environment and displays the most recent discovery from `data/daily-plan.json`. The catalog refreshes when a run discovers a changed topology. A manual spot or sweep revalidates the operator’s exact route and frequency grid before switching. If that path has disappeared, the page asks the operator to choose a current route. Manual runs share the scheduled runner’s station lock and write their request, readings and switch acknowledgements under `data/manual/`. A sweep accepts up to 1001 points on the selected band. Closing the browser leaves an accepted run under the runner’s control through cleanup.

A full run repeats a load or switch reading above the configured SWR limit and repeats a weekly deviation at its original frequency. After a sweep, the runner takes the strongest confirmed point on that route and tries up to three discriminating same-frequency controls. Load and qualified termination controls use the load limit. Antenna controls require a comparable weekly median. The archive records the original, repeat, control paths, results and remaining candidate components. The runner reconciles each isolation against other comparable in-limit crossings at the same frequency and band. A contradiction leaves the attribution inconclusive and the report lists the conflicting routes. A missing LOAD-2KA reference leaves a full check incomplete. Devices crossed by a flagged route remain distinguishable from devices without a measurement.

For weekly comparisons, the runner takes the most recent valid observation in each of the previous eight available UTC calendar weeks on the same route and frequency. A reading outside ±20% of the median triggers one immediate repeat before the route is released. Two readings outside the same limit flag the point for review. The stored reading includes the median, repeat and verdict. A clearing repeat supplies the healthy history value. Confirmed faults and unresolved repeats are excluded from the healthy median. Accepted-baseline and impedance changes are also repeated on the same route, and their confirmation state appears in the overview and report. Weekly comparisons begin after eight comparable weeks. Manual readings can be compared with this history and are kept in their own archive.

```bash
python daily.py run --output-dir data/daily
```

For commissioning, add one or more `--endpoint UID:port` arguments. Completion counts the selected visits. The report also shows the number of required endpoint-band measurements in the station-wide plan. Only one daily runner per host can operate at once. Choose a quiet station window for recurring execution. A local scheduler can invoke the same command using absolute interpreter, plan and output paths.

The tester builds each run’s routes from its fresh inventory and diagram and sends device MQTT commands for the physical switches. It checks the reported ownership and modes of every device on the path before tuning, after settling and around acquisition. A persistent analyzer failure suspends the run after one same-path retry. The archive identifies pending measurements and any controllers for which restoration could not be confirmed. All frequency commands address VNA-RE and all analyzer requests use its RigExpert interface.

For a full check, LOAD-2KA stays first. The planner scores the entire visit order, including the final return to NORMAL. It can change the route to an endpoint and move that visit in the same step, or exchange two routes while preserving coverage. A shared chain stays selected when it is also needed by the next visit. The optimizer preserves required antenna sweeps, switch-input spots, the bypass preference and comparable historical paths.

The primary score counts estimated relay output changes. Changing from one energized output to another counts a release and a selection. Keeping a band-independent output selected across bands has zero output changes, although the controller still receives and confirms the new band. Band filters, multi-output splitters and the known range transitions during the A1-80 sweep use their own output patterns. Fewer device commands break ties. The planner uses a bounded search and can re-order the remaining visits after a failure or an isolation measurement.

Each discovery reads the station driver’s local flow export for the device-to-driver mapping. The station uses `/opt/matrigs/nodered-data/projects/Matrigs-Driver/flow.json`. Set `MATRIGS_DRIVER_FLOW` to use another export. Ethernet selectors and devices without a recognized mapping use one estimated contact per selected connection. Each run’s plan lists these devices under `switching_estimate`. The expanded report shows the initial estimate and the actual confirmed command count. The first A1-80 position after acquisition has no independent readback.

The runner sends MODE commands to the newly required controllers first so their 50 ms settling intervals can overlap. It checks occupancy before each write, retains shared controllers in TEST, waits for each relay before changing it again and waits for the entire path before reading. It restores the devices it acquired on completion or interruption. VNA-RE stays tuned to its last test frequency.

For selected and diagnostic runs, the default `--order staged` keeps separate antenna and checkpoint stages. With `--order interleaved` the primary load references still run first, then the scheduler can reuse setup across stages.

New plans store band-compatible detours around individual devices. On a selected run, pass `--allow-fallback` to try an available detour when the fixed route fails its availability check. The report lists each alternate path separately and keeps the primary gap. RF alarms and failed switch acknowledgements use the original path for diagnosis. Diagnostic follow-ups recheck their original path and frequencies against the current catalog.

The tester allows 50 ms for a physical relay to settle after a mode or port command. Commands to independent devices can overlap their settling intervals. Before a second command to the same device, or before an RF reading, it waits only for the remaining interval. Browser and weekly checks share the 50 ms default. The CLI accepts `--settle-ms` to override it. Every spot or sweep point waits for VNA-RE to confirm its frequency and band and for a fresh analyzer reply at that frequency. After receiving the reading the tester can immediately tune the next frequency, change the route or start restoration. On A1-80 a range change uses the same settling interval between deselect and reselect and after the final selection. Points in the same range reuse the settled relays. A1-80 accepts measurements from 3500 through 3580 kHz and from 3660 through 3800 kHz, including all four edges. The antenna sweep and diagnostic repeats skip the receive-only interval between the two windows. The upper window changes relay state just above 3740 and 3770 kHz. During replay the runner trims older full-band sweeps to the same 36 frequencies. The report compares those points with earlier runs and draws the two windows separately. When A1-80 reports its 1-SINK selected on B80 in RX with the controller message `INVALID` / `no frequency for undefined`, the tester assumes the requested relay position and proceeds to acquire SWR. The command audit retains the controller reply. Each affected measurement carries its confirmation basis into the detailed report. Physical relay position has no independent readback in this check. Analyzer requests discard the previous cached reading and ignore retained data. A controller error, unavailable device or missing analyzer reply leaves a visible gap. Each run directory contains the plan, timestamps, switch command audit, analyzer JSONL and report. The runner exits with status 2 when requested primary measurements are incomplete. RF alerts are counted separately in `run.json`.

## Read the report

Open the run's `report.html` in a browser. The opening view gives test coverage, findings and the load response by band. Expand individual tests for curves and values, or choose **Expand measured tests** for the extensive view. The raw analyzer file includes return loss, phase and impedance magnitude when supplied.

Review a complete healthy run before using it as a baseline. Pass its directory to subsequent runs with `--baseline`. To regenerate an existing report offline:

```bash
python daily.py report data/daily/RUN --baseline data/daily/ACCEPTED_RUN
```

The report matches endpoint, complete path, band and frequency grid. A fixed accepted run detects gradual drift. With at least three prior comparable UTC days it also compares each frequency with the median of up to seven prior observed days. An antenna without either comparator is measured but awaits a baseline. Incomplete readings never enter history as a full sweep. For each terminated endpoint, the detailed view also shows resistance and reactance.

The device evidence table counts comparable, measured-only, flagged, incomplete and pending routes per device. A shared cable or contact can affect several devices’ counts. Qualified AB inputs show how many prior days support their particular route and band.

The complex reflection comparison uses Γ = (Z − 50 Ω) / (Z + 50 Ω), where Z = R + jX. With three or more comparable days, it flags a displacement of at least the larger of `--reflection-floor` (default 0.05) and four times the median historical distance from the componentwise median. It detects changes in impedance even when SWR stays the same.

The starting review thresholds are SWR above 1.5 on a load or screening route, and a pointwise SWR change of at least 0.30 in either direction. They are provisional and configurable via `--reference-limit` and `--swr-delta`. A high reading includes the cables, switches and endpoint in its route. Confirm the route and load before assigning a device fault.

When readings cross a threshold, the report writes a follow-up plan. It repeats the strongest flagged frequency for each metric on the original route. When available, it adds the nearest qualified upstream checkpoint, a same-band load comparison and a route that separates previously indistinguishable components. A flagged load route also gets a repeat on an alternate route that measured within the load limit at the same frequency, when available. All controls run at the original frequency. The follow-up plan stores the original values and thresholds, so a one-frequency repeat can confirm or clear a finding from a full sweep. Missing data, or a reversal in the direction of an SWR change, gives an inconclusive result. To run it:

```bash
python daily.py run --plan data/daily/RUN/followup-plan.json --output-dir data/diagnostics
```

Compare the repeat and checkpoint at the same frequency. A matched checkpoint supports the shared approach. The through contact and everything downstream remain in the suspect section. Shared port pairs on several flagged routes are listed as evidence. Route-dependent findings and ambiguous segments warrant reporting as such.

Fault isolation lists cable segments, through contacts and terminations separately. The report groups components that always occur together on eligible routes. When a repeat confirms an SWR finding, same-frequency controls with accepted healthy readings can narrow the possible region under the assumption of one persistent fault visible in SWR on each affected route. An unqualified screen needs a separate hardware qualification before assigning a fault.

To repeat the inactive-input commissioning experiment, use a new output file. The four isolated entries into TEST use cached, explicit, explicit and cached off selection, with four fresh VNA readings per entry and equal settling delays.

```bash
python commission_checkpoint.py --plan data/daily-plan.json --output data/checkpoint-abba.jsonl
```

Use `--first explicit` to reverse the starting condition on a second series.
