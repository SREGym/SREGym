"""A class representing a composite of mulitple applications"""

from concurrent.futures import ThreadPoolExecutor

from sregym.service.apps.base import Application
from sregym.service.kubectl import ContainerPlatformError


class CompositeApp:
    def __init__(self, apps: list[Application]):
        self.apps = {}
        for app in apps:
            if app.name in self.apps:
                print(f"[CompositeApp] same app name: {app.name}, continue.")
                continue
            self.apps[app.name] = app
        print(f"[CompositeApp] Apps: {self.apps}")
        self.name = "CompositeApp"
        self.app_name = "CompositeApp"
        self.namespaces = [app.namespace for app in self.apps.values()]
        # Kept for backwards compatibility; consumers that expect a single
        # namespace should prefer `namespaces` for composite apps.
        self.namespace = self.namespaces[0] if self.namespaces else None
        self.description = f"Composite application containing {len(self.apps)} apps: {', '.join(self.apps.keys())}"

    def _run_on_all(self, action: str, method_name: str):
        """Run one method on every app in parallel and raise if any of them failed.

        Every app runs to completion first, so one failure does not leave the
        others half-done. One failure is raised with its own type, so callers
        that check the exception type still work; the other failures are
        attached to it as notes. A ContainerPlatformError is raised first if
        there is one, otherwise the first failure in app order.
        """

        def run(app):
            print(f"[CompositeApp] {action} {app.name}...")
            getattr(app, method_name)()

        apps = list(self.apps.values())
        with ThreadPoolExecutor() as executor:
            futures = [executor.submit(run, app) for app in apps]
        failures = [(app, future.exception()) for app, future in zip(apps, futures, strict=True) if future.exception()]
        if not failures:
            return
        # main.py skips deploy retries only for ContainerPlatformError, so it goes first.
        # The sort is stable, so otherwise the first app in order still wins.
        failures.sort(key=lambda failure: not isinstance(failure[1], ContainerPlatformError))

        _, first = failures[0]
        first.add_note(f"[CompositeApp] {method_name}() failed for {len(failures)} of {len(apps)} apps")
        for app, error in failures[1:]:
            first.add_note(f"[CompositeApp] {app.name}: {type(error).__name__}: {error}")
        raise first

    def deploy(self):
        self._run_on_all("Deploying", "deploy")

    def start_workload(self):
        self._run_on_all("Starting workload for", "start_workload")

    def cleanup(self):
        self._run_on_all("Cleaning up", "cleanup")
