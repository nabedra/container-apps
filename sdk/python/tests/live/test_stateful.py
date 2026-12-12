"""SDK-12, 14, 17 and 19 against a real cluster: autoscaling, persistent data, usage and costs."""

from __future__ import annotations

import time
import unittest
from datetime import datetime, timezone
from decimal import Decimal

from nabedra_container_apps import (
    App, Autoscale, Cron, Metric, NotFoundError, PodSpec, Price, PriceSheet, Route, Volume,
)

from .support import IMAGE, LiveCase, http_get, serve_spec, wait_until, ROUTE_HOSTS


class TestAutoscale(LiveCase):
    def desired(self, app_id: str) -> int:
        return self.cluster.apps.status(app_id).desired_pods

    def push_until(self, app_id: str, value: float, want: int, timeout: float, what: str) -> None:
        """Pushes ``value`` every 5 s (fresher than ``max_age``) until the app wants ``want`` pods."""
        def check() -> bool:
            self.cluster.apps.metrics_push(app_id, "queue_depth", value)
            return self.desired(app_id) == want
        wait_until(check, timeout, what, every=5.0)

    def test_sdk_12_external_metric_drives_the_count_within_the_bounds(self) -> None:
        app_id = self.name("s12")

        def declare(maximum: int) -> App:
            scale = Autoscale(min=1, max=maximum, scale_up_cooldown="5s", scale_down_cooldown="10s",
                              rules=[Metric.custom("queue_depth", target=100, source="external", max_age="20s")])
            return App(app_id, pod_spec=serve_spec("scale"), scale=scale)

        self.deploy_ready(declare(4))
        self.assertEqual(self.desired(app_id), 1)
        self.push_until(app_id, 250, 3, 90, "250 queued to give ceil(250/100) = 3 pods")
        self.push_until(app_id, 10000, 4, 90, "10000 queued to be clamped to max = 4")
        again = self.cluster.apps.deploy(declare(4))
        self.assertEqual(again.action, "unchanged")
        time.sleep(10)
        self.assertEqual(self.desired(app_id), 4, "an identical redeploy keeps the autoscaled count")
        lower = self.cluster.apps.deploy(declare(2))
        self.assertIn(lower.action, ("updated",))
        wait_until(lambda: self.desired(app_id) == 2, 60, "the count to follow a lowered max of 2")
        self.push_until(app_id, 0, 1, 120, "0 queued to give min = 1 after the cooldown")

    def test_sdk_12_stale_samples_never_scale_down(self) -> None:
        app_id = self.name("s12s")
        scale = Autoscale(min=1, max=3, scale_up_cooldown="5s", scale_down_cooldown="10s",
                          rules=[Metric.custom("queue_depth", target=100, source="external", max_age="20s")])
        self.deploy_ready(App(app_id, pod_spec=serve_spec("stale"), scale=scale))
        self.push_until(app_id, 300, 3, 90, "300 queued to give 3 pods")
        time.sleep(60)  # three max_age without a sample
        self.assertEqual(self.desired(app_id), 3, "a stale metric must not scale the app down")


class TestStateful(LiveCase):
    def test_sdk_14_persistent_data_survives_a_restart_and_a_retained_volume_outlives_the_app(self) -> None:
        if not ROUTE_HOSTS:
            self.skipTest("NCA_ROUTE_HOSTS is not set")
        app_id = self.name("s14")
        host = f"{app_id}.live.test"
        command = ("mkdir -p /data/www && echo ok > /data/www/index.html && echo boot >> /data/www/boots && "
                   "exec httpd -f -p 8080 -h /data/www")
        pod = PodSpec(IMAGE, port=8080, cpu=0.05, memory="32Mi", health="/", command=["sh", "-c", command])
        app = App(app_id, pod_spec=pod, routes=[Route(host, https=False)],
                  volumes={"/data": Volume("state", type="persistent", size="16Mi", retain=True)})
        self.deploy_ready(app)
        self.ingress(host, "ok")
        first = self.cluster.apps.pods(app_id)[0]
        self.cluster.apps.restart(app_id).wait_ready(timeout="3m")

        def boots() -> int:
            status, body = http_get(ROUTE_HOSTS[0], host, "/boots")
            return len(body.split()) if status == 200 else 0

        wait_until(lambda: boots() == 2, 90, "the restarted pod to see the first boot's file on the same volume")
        pods = self.cluster.apps.pods(app_id)
        self.assertEqual(len([p for p in pods if p.status in ("running", "ready")]), 1, "a slot never has two pods")
        self.assertEqual(pods[0].machine_id, first.machine_id, "a local volume pins its pod to its machine")
        statuses = self.cluster.volumes.status(app_id, "state")
        self.assertEqual([(v.slot, v.backing, v.state) for v in statuses][0][:2], (0, "local"))
        self.cluster.apps.remove(app_id)
        self.assertEqual([v.slot for v in self.cluster.volumes.status(app_id, "state")], [0], "the retained volume outlives the app")
        self.cluster.apps.deploy(app)  # same declaration again: the data is back
        self.addCleanup(self.cluster.apps.remove, app_id)
        wait_until(lambda: boots() == 3, 120, "the redeployed app to find the retained data")


class TestUsage(LiveCase):
    """SDK-17 and SDK-19: one cron run of known size, found by its own label."""

    def run_cron(self, label: str) -> tuple[object, str]:
        cron_id = self.own_cron(self.name("s17"))
        pod = PodSpec(IMAGE, command=["sh", "-c", "sleep 30"], cpu=0.5, memory="128Mi")
        self.cluster.crons.deploy(Cron(cron_id, pod_spec=pod, labels={"live-case": label}))
        run = self.cluster.crons.runs.trigger(cron_id)
        done = self.cluster.crons.runs.wait(run.id, timeout="5m")
        self.assertEqual(done.state, "succeeded")
        done = wait_until(lambda: (lambda r: r if r.usage is not None else None)(self.cluster.crons.runs.get(run.id)),
                          480, "the run's usage to reach the controllers (workers report every settle, at most 5 min)", every=10.0)
        return done, cron_id

    def test_sdk_17_and_19_reserved_usage_matches_the_pod_lifetime_and_costs_follow_the_sheet(self) -> None:
        label = f"case-{int(time.time())}"
        done, _ = self.run_cron(label)
        usage = done.usage
        self.assertGreaterEqual(usage.pod_ms, 30_000)
        self.assertLessEqual(usage.pod_ms, 30_000 + 60_000, "placement-to-stop includes the pull and start, not minutes")
        self.assertAlmostEqual(usage.cpu_reserved_core_ms / usage.pod_ms, 0.5, delta=0.01)
        self.assertAlmostEqual(usage.memory_reserved_mib_ms / usage.pod_ms, 128.0, delta=1.0)
        self.assertTrue(usage.complete)

        day = datetime.now(timezone.utc).date()
        rows = self.cluster.usage.query(day, day, labels={"live-case": label})
        self.assertEqual(sum(r.pod_ms for r in rows), usage.pod_ms, "the day's rows equal the run's own usage")
        self.assertEqual(sum(r.cpu_reserved_core_ms for r in rows), usage.cpu_reserved_core_ms)

        try:
            previous = self.cluster.prices.get()
        except NotFoundError:
            previous = None
        sheet = PriceSheet(currency="USD", basis="reserved", rules=[
            Price(match={"live-no-such-label": "x"}, cpu_core_hour="100000"),
            Price(cpu_core_hour="3600", memory_gib_hour="0", disk_gib_month="0")])
        self.cluster.prices.deploy(sheet)
        if previous is None:
            self.addCleanup(self.cluster.prices.remove)
        else:
            self.addCleanup(self.cluster.prices.deploy, previous)
        costs = self.cluster.usage.costs(day, day, labels={"live-case": label})
        cpu = sum((c.cpu for c in costs), Decimal(0))
        # 3600 per core-hour is 1 per core-second; money is rounded once per row to the minor unit (v2.md CostRow)
        expected = Decimal(usage.cpu_reserved_core_ms) / Decimal(1000)
        self.assertLessEqual(abs(cpu - expected), Decimal("0.01"), "first matching rule: only the default rule matches")
        doubled = PriceSheet(currency="USD", basis="reserved", rules=[Price(cpu_core_hour="7200")])
        trial = self.cluster.usage.costs(day, day, labels={"live-case": label}, prices=doubled)
        self.assertLessEqual(abs(sum((c.cpu for c in trial), Decimal(0)) - 2 * expected), Decimal("0.01"))
        self.assertEqual(self.cluster.prices.get().rules[-1].cpu_core_hour, "3600", "prices= is never stored")


if __name__ == "__main__":
    unittest.main()
