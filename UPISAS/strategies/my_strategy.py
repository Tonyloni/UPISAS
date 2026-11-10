import time
from UPISAS.strategy import Strategy


class MyStrategy(Strategy):
    """
    Keeps RESTAURANT-SERVICE alive. When no instance of it is ACTIVE or BOOTING
    (the challenge kills its only instance at 120 s), start one new instance,
    then wait for it to boot instead of adding one per loop iteration.
    """
    SERVICE = "RESTAURANT-SERVICE"
    IMPLEMENTATION = "restaurant-service"
    BOOT_GRACE_S = 90   # a new SEFA instance needs ~20-40 s to register; do not re-add before this

    def analyze(self):
        service = self.knowledge.monitored_data["services"][-1].get(self.SERVICE)

        requested_at = self.knowledge.analysis_data.get("restaurant_add_requested_at")
        if requested_at is not None:
            if time.monotonic() - requested_at < self.BOOT_GRACE_S:
                return False
            self.knowledge.analysis_data.pop("restaurant_add_requested_at", None)

        if service is None:
            print(f"[DOWN] {self.SERVICE}")
            return True

        statuses = [s.get("status") for s in service.get("snapshot", [])]

        if not statuses:
            return False

        if any(status in ("ACTIVE", "BOOTING") for status in statuses):
            return False

        return all(
            status in ("FAILED", "UNREACHABLE", "SHUTDOWN")
            for status in statuses
        )

    def plan(self):
        self.knowledge.plan_data = {
            "operation": "addInstances",
            "parameters": {"serviceImplementationName": self.IMPLEMENTATION, "numberOfInstances": 1},
        }
        self.knowledge.analysis_data["restaurant_add_requested_at"] = time.monotonic()
        print(f"[Plan]\tadd 1 instance of {self.IMPLEMENTATION}")
        return True
