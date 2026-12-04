"""Strategy for RAMSES, Code Challenge 2: analyze() and plan(); monitor() and execute() are the base class's.

analyze() reads the newest /monitor answer and works out, for every instance, its window since the answer
before (requests, failed requests, time spent). An instance is "parked", it must not get requests, when it
is over the limits of its service for two windows while another instance of the service is clearly better.

plan() plans one action per round, the first one that is needed:
  1. addInstances, one instance: a service has no ACTIVE instance (the rule of the naive strategy) or is
     over a limit two windows in a row. Ordering and the restaurant, if they had a single instance alive,
     also get one when /monitor gives no data and the last answer did not show which service lost one.
  2. changeLBWeights: every instance that serves gets a weight (the eldest 1.0, the others an equal part
     of 1); the ones that must not get requests get 2.0, behind the end of the load balancer's walk.
No instance is ever removed. A dead payment or delivery proxy is handled as in the naive strategy: it gets
a new instance only when it is in the answer without an ACTIVE instance.
"""
import time

from UPISAS.strategy import Strategy

# Per service the lowest availability and the highest mean response time (ms) that are still fine:
# the limits of the naive strategy.
LIMITS = {
    "RESTAURANT-SERVICE": (0.90, 90),
    "ORDERING-SERVICE": (0.87, 800),
    "PAYMENT-PROXY-SERVICE": (0.92, 500),
    "DELIVERY-PROXY-SERVICE": (0.92, 500),
}
# Ordering calls these two through a circuit breaker with a fallback, so it answers without them: for a dead
# instance of theirs the strategy does no more than the naive one.
OPTIONAL = {"PAYMENT-PROXY-SERVICE", "DELIVERY-PROXY-SERVICE"}
MIN_REQUESTS = 5        # a window with fewer requests is not judged
PERSISTENCE = 2         # answers in a row that must show the same: over a limit, or nobody there who serves
MAX_INSTANCES = 5       # per service
WAIT_LISTED = 60        # seconds an instance that was asked for gets to show up in /monitor
WAIT_SERVING = 120      # seconds it gets to answer its first requests
FAIR_SHARE = 0.25       # an instance with a smaller part of the requests does not show that another one is bad
LESS_AVAILABLE = 0.1    # "clearly worse" is an availability this much lower
SLOWER = 1.5            # or this many times the response time
ASIDE = 2.0             # load-balancer weight of an instance that must not get requests


def totals(entry):
    """What an instance did since it started: (requests, failed requests, ms spent on the other requests).
    None when the probe has no metrics of it. A request failed when its HTTP status is 500 or above."""
    metrics = entry.get("httpMetrics")
    if not metrics:
        return None
    count, failed, spent = 0, 0, 0.0
    for endpoint in metrics.values():
        for outcome in (endpoint.get("outcomeMetrics") or {}).values():
            count += outcome["count"]
            if outcome["status"] >= 500:
                failed += outcome["count"]
            else:
                spent += outcome.get("totalDuration") or 0
    return count, failed, spent


def since(before, now):
    """The difference between two totals(): what the instance did in between."""
    if before is None or any(new < old for old, new in zip(before, now)):   # its first totals, or it restarted:
        return now                                                          # count from zero
    return tuple(new - old for old, new in zip(before, now))


def quality(window):
    """(availability, mean response time in ms) of a window that has requests."""
    good = window["requests"] - window["failed"]
    return good / window["requests"], (window["spent"] / good if good else None)


def over_limits(name, window):
    """Whether a window of this service is under its availability or above its response time."""
    (availability, response_time), (lowest, slowest) = quality(window), LIMITS[name]
    return availability < lowest or (response_time is not None and response_time > slowest)


def clearly_worse(window, other):
    """Whether the first window is so much worse than the other one that the difference is no accident."""
    (availability, response_time), (their_availability, their_response_time) = quality(window), quality(other)
    return (availability <= their_availability - LESS_AVAILABLE
            or (response_time is not None and response_time >= SLOWER * their_response_time))


class MyStrategy(Strategy):

    def __init__(self, exemplar):
        super().__init__(exemplar)
        self.clock = time.monotonic                     # seconds
        self.services = self.knowledge.analysis_data    # service name -> what is known about the service
        self.answers = 0                                # /monitor answers that have been seen
        self.blind = False                              # whether the newest round brought no data at all

    def analyze(self):
        """Brings self.services up to date with the newest /monitor answer. False as long as no answer has told
        anything: there is nothing to plan from."""
        history = self.knowledge.monitored_data.get("services") or []
        answer = history[-1] if len(history) > self.answers else {}     # no new answer: /monitor gave an error
        self.answers = len(history)
        # Nothing about any service: the probe could not list them. plan() goes by what the last answer said.
        self.blind = not any((answer.get(name) or {}).get("snapshot") for name in LIMITS)
        if not self.blind:
            first = not self.services
            for name in LIMITS:
                self.look_at(name, answer.get(name) or {}, first)
        return bool(self.services)

    def look_at(self, name, answer, first):
        """One service in one /monitor answer. first: no answer was looked at before this one."""
        service = self.services.setdefault(name, {
            "implementation": None,     # what addInstances needs to start another instance
            "instances": {},            # instance id -> what is known about the instance, eldest first
            "present": False,           # whether the newest answer has the service at all
            "count": 0,                 # how many instances RAMSES lists
            "over": 0,                  # windows in a row in which the service was over its limits
            "asked": None,              # when an instance was asked for that is still on its way
            "before": set(),            # the instances that were known at that moment
            "weights": {},              # its load-balancer weights: what RAMSES had at first, then the planned ones
            "nobody": 0})               # answers in a row without an instance that serves
        service["implementation"] = answer.get("currentImplementationId") or service["implementation"]
        service["present"] = bool(answer)
        service["count"] = len(answer.get("instances") or [])
        # Until the strategy plans weights itself, RAMSES can have some of an earlier run.
        service["weights"] = service["weights"] or (answer.get("instanceConfig") or {}).get("loadBalancerWeights") or {}
        instances = service["instances"]
        for instance in instances.values():     # until this answer says something else
            instance.update(listed=False, active=False, alive=False, requests=0, failed=0, spent=0.0)

        for entry in answer.get("snapshot") or []:
            read = totals(entry)
            instance = instances.setdefault(entry["instanceId"], {
                "totals": read if first else None,  # there from the start: count from now on. Came later: from zero
                "answered": 0, "streak": 0, "parked": False})
            count, failed, spent = since(instance["totals"], read) if read else (0, 0, 0.0)
            instance["totals"] = read or instance["totals"]     # a read without metrics keeps the old totals
            instance["answered"] += count
            active = entry.get("status") == "ACTIVE"
            # Alive also when the probe calls it unreachable and it still answers: a false alarm.
            instance.update(listed=True, requests=count, failed=failed, spent=spent,
                            active=active, alive=active or count > 0)
            if count >= MIN_REQUESTS:
                instance["streak"] = instance["streak"] + 1 if over_limits(name, instance) else 0

        # Park an instance that stays over the limits while a healthy one shows that it can be done better.
        listed = [instance for instance in instances.values() if instance["listed"]]
        fair = max(MIN_REQUESTS, FAIR_SHARE * sum(instance["requests"] for instance in listed))
        healthy = [instance for instance in listed
                   if instance["alive"] and not instance["parked"]
                   and instance["requests"] >= fair and not over_limits(name, instance)]
        for key, instance in instances.items():
            if (not instance["parked"] and instance["requests"] >= MIN_REQUESTS
                    and instance["streak"] >= PERSISTENCE
                    and any(clearly_worse(instance, other) for other in healthy)):
                instance["parked"] = True
                print(f"[Analyze]\t{name}: {key} is parked, quality {quality(instance)}")
        # Better a bad instance than none: when nobody else has served for two answers in a row, the parked
        # ones serve again. One answer is not enough: the probe may have failed to read an instance once.
        # An instance that has not answered a request yet is nobody who serves: no caller may know it.
        serves = any(instance["alive"] and not instance["parked"] and instance["answered"] for instance in listed)
        service["nobody"] = 0 if serves else service["nobody"] + 1
        if service["nobody"] >= PERSISTENCE:
            for key, instance in instances.items():
                if instance["alive"] and instance["parked"]:
                    instance.update(parked=False, streak=0)
                    print(f"[Analyze]\t{name}: {key} serves again, no other instance is alive")

        # Is the instance that was asked for still on its way?
        if service["asked"] is not None:
            new = [instance for key, instance in instances.items() if key not in service["before"]]
            patience = WAIT_SERVING if new else WAIT_LISTED
            if (any(instance["answered"] >= MIN_REQUESTS for instance in new)
                    or self.clock() - service["asked"] >= patience):
                service["asked"] = None         # it answers requests, or it will not come any more

        # The service as a whole: what its instances that are not parked did together.
        whole = {key: sum(instance[key] for instance in listed if not instance["parked"])
                 for key in ("requests", "failed", "spent")}
        judged = service["asked"] is None and whole["requests"] >= MIN_REQUESTS
        service["over"] = service["over"] + 1 if judged and over_limits(name, whole) else 0

    def plan(self):
        """Puts the action that is needed first into knowledge.plan_data. False when none is needed."""
        # No data: a service has no instance left that is up. One that the last answer showed without a living
        # instance is that service. If there is none, it can be any that had a single instance alive.
        alive = {name: sum(instance["alive"] for instance in service["instances"].values())
                 for name, service in self.services.items()}
        known = any(service["present"] and not alive[name] for name, service in self.services.items())
        for name, service in self.services.items():     # 1. a service that needs an instance
            active = any(instance["active"] for instance in service["instances"].values())
            nobody = not active and (service["present"] or name not in OPTIONAL)
            unseen = self.blind and not known and name not in OPTIONAL and alive[name] < 2
            room = service["asked"] is None and service["implementation"] and service["count"] < MAX_INSTANCES
            if room and (nobody or unseen or service["over"] >= PERSISTENCE):
                why = "no instance is ACTIVE" if not active else "no data" if unseen else "over its limits"
                print(f"[Plan]\t{name}: {why}, one more instance")
                service.update(asked=self.clock(), before=set(service["instances"]), over=0)
                self.knowledge.plan_data = {"operation": "addInstances", "parameters": {
                    "serviceImplementationName": service["implementation"], "numberOfInstances": 1}}
                return True
        for name, service in self.services.items():     # 2. a service that needs other weights
            instances = service["instances"]
            serving = [key for key, instance in instances.items() if instance["alive"] and not instance["parked"]]
            # Not serving, and a caller may know it: an instance that has a weight, a parked one, and a dead one
            # that is still listed (not of a proxy).
            aside = [key for key, instance in instances.items()
                     if key not in serving and (key in service["weights"] or (
                         instance["listed"] and (instance["alive"] or name not in OPTIONAL)))]
            if serving and (aside or service["weights"]):
                weights = {key: 1.0 / len(serving) for key in serving[1:]}
                weights[serving[0]] = 1.0
                weights.update(dict.fromkeys(aside, ASIDE))
                if weights != service["weights"]:
                    print(f"[Plan]\t{name}: requests for {serving} only")
                    service["weights"] = weights
                    self.knowledge.plan_data = {"operation": "changeLBWeights", "parameters": {
                        "serviceId": name, "newWeights": weights, "instancesToRemoveWeightOf": []}}
                    return True
        return False
