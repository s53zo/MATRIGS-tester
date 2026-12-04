"""Optional Chromium regression checks. All page and API requests use offline fixtures."""

from pathlib import Path
import unittest
from urllib.parse import urlsplit

try:
    from playwright.sync_api import expect, sync_playwright
except ImportError:
    sync_playwright = None


@unittest.skipUnless(sync_playwright, "Playwright is required for the browser checks")
class ManualBrowserTests(unittest.TestCase):
    def test_exact_route_and_inflight_switch_with_second_tab_history_refresh(self):
        root = Path(__file__).resolve().parents[1]
        stamp = "2026-01-01T10:00:00Z"
        revision = 0
        requests = []
        polls = []
        direct = dict(
            endpoint="ANT:1",
            band="B20",
            role="Antenna",
            path=["VNA:A", "AMP:IN", "AMP:OUT", "ANT:1"],
            default=14100000,
            limits=[14000000, 14350000],
            last_measured=stamp,
            bypass=False,
        )
        bypass = dict(
            direct,
            path=["VNA:A", "BPF-TX-B-BYPASS:1", "BPF-TX-B-BYPASS:A", "ANT:1"],
            bypass=True,
        )
        device = dict(
            role="Measurement endpoint",
            type="ANTENNA",
            bands=["B20"],
            direct=True,
            routes=[dict(id="direct", port="1"), dict(id="bypass", port="1")],
            status="Measured",
            color="green",
            last_measured=stamp,
            last_route_reading=stamp,
        )
        amp = dict(
            device,
            role="Passthrough",
            type="AMP",
            direct=False,
            last_measured=None,
            routes=[dict(id="direct", port="IN-OUT")],
        )

        def reading():
            return dict(f=14100000, SWR=1.1 + revision, R=50, X=0, ts=stamp)

        def reply(route):
            path = urlsplit(route.request.url).path
            if path == "/":
                route.fulfill(
                    path=root / "device_review.html", content_type="text/html"
                )
            elif path == "/measurement-chart.js":
                route.fulfill(
                    path=root / "measurement-chart.js", content_type="text/javascript"
                )
            elif path == "/api/devices":
                route.fulfill(
                    json=dict(
                        routes={"direct": direct, "bypass": bypass},
                        devices={"ANT": device, "AMP": amp},
                        catalog_version="v1",
                        max_points=1001,
                        measurement_revision=revision,
                    )
                )
            elif path == "/api/overview":
                route.fulfill(
                    json=dict(
                        last=None,
                        active=None,
                        busy=False,
                        error=None,
                        catalog_version="v1",
                        measurement_revision=revision,
                    )
                )
            elif path.startswith("/api/history/"):
                route.fulfill(
                    json=dict(
                        kind="Manual",
                        ts=stamp,
                        readings=[reading()],
                        previous=[],
                        error=None,
                    )
                )
            elif path == "/api/antenna-history/ANT":
                curve = dict(
                    kind="Manual",
                    route="direct",
                    ts=stamp,
                    readings=[reading()],
                    previous=[],
                    complete=True,
                )
                route.fulfill(json=dict(latest=reading(), bands={"B20": curve}))
            elif path == "/api/tests":
                requests.append(route.request.post_data_json)
                route.fulfill(json={"id": requests[-1]["id"]})
            elif path.startswith("/api/tests/"):
                polls.append(route)
            else:
                route.abort()

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                context = browser.new_context()
                context.route("**/*", reply)
                first, second = context.new_page(), context.new_page()
                second.clock.install()
                errors = []
                for page in (first, second):
                    page.on("pageerror", lambda exc: errors.append(str(exc)))
                    page.goto("http://matrigs.test/")
                second.locator('[data-name="ANT"]').hover()
                expect(second.locator("#mr-tip-reading")).to_contain_text("1.100")
                first.locator('[data-name="ANT"]').click()
                first.locator("#mr-test").click()
                self.assertEqual(
                    first.locator("#mr-route option").evaluate_all(
                        "opts => opts.map(opt => opt.value)"
                    ),
                    ["", "bypass"],
                )
                first.select_option("#mr-route", "bypass")
                expect(first.locator("#mr-path")).to_contain_text("BPF-TX-B-BYPASS")
                first.locator("#mr-test").click()
                first.select_option("#mr-route", "direct")
                first.locator("#mr-exact").click()
                expect(first.locator("#mr-form-title")).to_contain_text("Exact-route")
                with first.expect_request("**/api/tests/*"):
                    first.locator("#mr-measure").click()
                self.assertEqual(requests[0]["route"], "direct")
                first.evaluate("location.hash='device=AMP'")
                expect(first.locator("#mr-name")).to_have_text("AMP")
                self.assertEqual(first.locator("#mr-route").input_value(), "direct")
                expect(first.locator("#mr-live")).to_be_hidden()
                self.assertEqual(len(polls), 1)
                revision = 1
                polls[0].fulfill(
                    json=dict(
                        id=requests[0]["id"],
                        route="direct",
                        endpoint="ANT:1",
                        state="complete",
                        total=1,
                        readings=[reading()],
                        error=None,
                    )
                )
                expect(first.locator("#mr-measure")).to_be_enabled()
                expect(first.locator("#mr-live")).to_be_hidden()
                # Advance only the second tab's scheduled overview poll.
                with second.expect_response("**/api/devices"):
                    second.clock.fast_forward(16000)
                second.locator("#mr-health").hover()
                second.locator('[data-name="ANT"]').hover()
                expect(second.locator("#mr-tip-reading")).to_contain_text("2.100")
                self.assertEqual(errors, [])
            finally:
                browser.close()
