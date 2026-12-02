# Daily MATRIGS check

Use the station's Python 3.10+ virtual environment with paho-mqtt 2.x, pandas and networkx. The plan builder uses the existing mosquitto_sub executable. Install the dependencies with `pip install -r requirements.txt`. Run commands from the repository root during a station test window with the VNA available for exclusive use.

## Prepare a fixed plan

```bash
python daily.py plan --output data/daily-plan.json
```

Planning reads the configured diagram and MQTT device inventory. Keep the saved plan for subsequent days. Regenerate after wiring or configuration changes and review the reported gaps. Each run archives the exact plan it used. Supplemental spot routes through the dummy load or AB inputs exercise additional connections and filter bands missed by the fixed antenna routes.

| Stage | Daily measurement |
| --- | --- |
| Load reference | LOAD-2KA through a fixed path per band at 1.900, 3.650, 7.100, 14.175, 21.225 and 28.850 MHz. |
| Antennas | One fixed route per reachable antenna and supported band. Take the 50 v11 frequencies from 1 kHz inside the lower band edge to 1 kHz inside the upper edge. Multiband antennas can require different filter or multiplexer connections on different bands. |
| Qualified inputs | Reach an inactive branch of a physical 2x1 or RXTX2x1. Explicitly deselect both branch connections and check the reported state before measuring. |
| Other physical inputs | Screen reachable 2x1 inputs using the same measurement. These remain unqualified for fault isolation. Virtual AB-B3-VNA appears only as a routing control. A 1x2 can be exercised through downstream endpoints. |

The default spot bands are 160, 20 and 10 m. The entire AB device shares a maximum of three spot frequencies across its two inputs. The planner substitutes a band when needed to reach a band-limited branch. Band filtering uses each device's supported bands and band-labelled multiplexer pins. The set of candidate physical connections follows the graph builder's input-to-output model. Reported coverage counts exact internal port pairs; residual connections and unreachable endpoints stay visible.

Both inputs of AB-AMP-A are initially qualified from the live branch-state comparison. To qualify another physical input, measure the same approach in the inactive, through and inactive states, holding frequency and downstream selection fixed. Look for a repeatable matched inactive response and a distinguishable through response. An indistinguishable response leaves the input unqualified. Once verified, add the exact input with a repeated `--qualified UID:port` option when building the plan.

## Run and inspect

```bash
python daily.py run --plan data/daily-plan.json --output-dir data/daily
```

For commissioning, add one or more `--endpoint UID:port` arguments. The full plan remains the coverage denominator. Only one daily runner per host can operate at once. Choose a quiet station window for recurring execution. A local scheduler can invoke the same command using absolute interpreter, plan and output paths.

Within each stage the next route minimizes the number of devices whose required port pair or band changes. The controller reads the current state before sending an INTERNAL command, retains common route devices in TEST and restores departed devices to NORMAL. On completion or an interrupt it restores every device it took into TEST and checks MODE. The tester leaves the source tuned to its last test frequency.

The tester waits 100 ms after entering TEST, 25 ms after route preparation and 100 ms after setting source frequency. It also waits 100 ms immediately before and after each analyzer request, including timeouts. Adjust only this last pair with `--settle-ms`. A1-80 additionally deselects and reselects its sink after tuning with 20 ms pauses. Analyzer requests discard the previous cached reading and ignore retained data. A controller error, unavailable device or missing analyzer reply leaves a visible gap. Each run directory contains the plan, timestamps, switch command audit, analyzer JSONL and report.

## Read the report

Open the run's `report.html` in a browser. The opening view gives test coverage, findings and the load response by band. Expand individual tests for curves and values, or choose **Expand measured tests** for the extensive view. The raw analyzer file includes return loss, phase and impedance magnitude when supplied.

Review a complete healthy run before using it as a baseline. Pass its directory to subsequent runs with `--baseline`. To regenerate an existing report offline:

```bash
python daily.py report data/daily/RUN --baseline data/daily/ACCEPTED_RUN
```

The report matches endpoint, complete path, band and frequency grid. A fixed accepted run detects gradual drift. With at least three prior comparable UTC days it also compares each frequency with the median of up to seven prior observed days. An antenna without either comparator is measured but awaits a baseline. Incomplete readings never enter history as a full sweep. For each terminated endpoint, the detailed view also shows resistance and reactance.

The starting review thresholds are SWR above 1.5 on a load or screening route, and a pointwise SWR change of at least 0.30 in either direction. They are provisional and configurable via `--reference-limit` and `--swr-delta`. A high reading includes the cables, switches and endpoint in its route. Confirm the route and load before assigning a device fault.

When readings cross a threshold, the report writes a follow-up plan. It repeats the flagged frequencies on their original routes and adds the nearest qualified upstream checkpoint and the same-band load comparison where available. To run it:

```bash
python daily.py run --plan data/daily/RUN/followup-plan.json --output-dir data/diagnostics
```

Compare the repeat and checkpoint at the same frequency. A matched checkpoint supports the shared approach. The through contact and everything downstream remain in the suspect section. Shared port pairs on several flagged routes are listed as evidence. Route-dependent findings and ambiguous segments warrant reporting as such.
