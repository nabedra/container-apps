# VPOD-005 portless worker smoke

A BusyBox worker asserted in its startup command that the `PORT` environment variable was absent, logged confirmation and then ran without a listener. The SDK read its startup marker and reported the pod ready. The pod read also returned the requested CPU and memory reservations and caps.

The [full live check](VPOD-005-live.md) covers the delayed service, metrics-only and crash-looping workers, 60-second wedged-process observation, invalid route, health and grant requests and default-probe control.

- [SDK smoke and linked raw results](../lifecycle/VLIFE-001.md)
