"""sandbox-runner (Phase 6.3 S4): runs sandbox jobs on a dedicated host.

A standalone process with no database, Redis, Celery or app secrets. It pulls work from the
app's internal job API with its runner key, downloads and verifies each workspace archive,
runs it with the unchanged DockerExecutor while heartbeating the lease, and posts the result.
"""
