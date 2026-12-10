"""SDK-04 against a real cluster: a tag is pinned to a digest when it is deployed.

Moving a mutable tag needs a registry the test may push to, which a client with only Python does
not have, so "a changed tag does not affect an unchanged deploy" and "a refresh updates only when the
digest changed" are shown here only for the unchanged-digest half. Covered: the pin, the no-op, the
explicit refresh and the rollback to the historical digest.
"""

from __future__ import annotations

import re
import unittest

from .support import IMAGE, LiveCase, serve_app

DIGEST = re.compile(r"@sha256:[0-9a-f]{64}$")


class TestImages(LiveCase):
    def test_sdk_04_a_deployed_tag_is_pinned_to_a_digest_that_unchanged_deploys_and_rollback_keep(self) -> None:
        app_id = self.name("s04")
        self.deploy_ready(serve_app(app_id, "pinned"))
        first = self.cluster.apps.history(app_id)[0]
        pinned = list(first.resolved_images.values())
        self.assertTrue(pinned and all(DIGEST.search(image) for image in pinned), first.resolved_images)
        self.assertEqual(self.cluster.images.resolve(IMAGE), pinned[0], "resolve() answers the digest the deploy pinned")

        same = self.cluster.apps.deploy(serve_app(app_id, "pinned"))
        self.assertEqual(same.action, "unchanged")
        refreshed = self.cluster.apps.deploy(serve_app(app_id, "pinned"), refresh_images=True)
        self.assertEqual(refreshed.action, "unchanged", "a refresh whose digest did not change is no rollout")
        self.assertEqual(len(self.cluster.apps.history(app_id)), 1)

        self.cluster.apps.deploy(serve_app(app_id, "second")).wait_ready(timeout="3m")
        history = self.cluster.apps.history(app_id)
        self.assertEqual(len(history), 2)
        back = self.cluster.apps.rollback(app_id, first.id)
        back.wait_ready(timeout="3m")
        newest = self.cluster.apps.history(app_id)[0]
        self.assertEqual(newest.resolved_images, first.resolved_images, "rollback uses the historical digest")
        self.assertEqual(newest.spec["pod_spec"]["command"], first.spec["pod_spec"]["command"])


if __name__ == "__main__":
    unittest.main()
