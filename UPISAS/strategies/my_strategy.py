"""Strategy for RAMSES, Code Challenge 3: the strategy of Code Challenge 2 with what its feedback asked for
(parking without waiting, a second chance for a parked instance, removing parked instances), a rule for the
services ordering calls and a forecast of the response time. analyze() and plan(); monitor() and execute()
are the base class's.

analyze() reads the newest /monitor answer and works out, for every instance, its window since the answer
before (requests, failed requests, time spent). An instance is "parked", it must not get requests, when it
is over the limits of its service for two windows while another instance of the service is clearly better,
or while the instance that was asked for to replace it is ACTIVE: it does not first have to prove itself.
Per service it also keeps the response time of the best instance in the last windows: if it goes on rising
as it did, that says where the service will be when an instance that is asked for now starts to serve.
A parked instance gets a second chance: once every caller has left it (30 s with no requests), it serves again
when the instances that serve are over the limits together for two windows, before another one is asked for.
Its first window is its trial: still over the limits, it is parked again and gets no other chance.
Ordering calls the restaurant and the two proxies: while one of them is in trouble, ordering's response
time is not judged (for 120 s at most), because it is theirs; its availability always is.

plan() plans one action per round, the first one that is needed:
  0. changeProperty, in the first round: ordering's circuit breakers for the payment and the delivery proxy
     are set to open on slow calls, so ordering answers with its fallback instead of waiting for a slow
     proxy, while rules 1 to 4 repair the proxy. The settings stay: putting them back reloads ordering
     and resets the breakers, which cost requests in the last seconds of a run when it was measured.
  1. addInstances, one instance: a service has no ACTIVE instance (the rule of the naive strategy) or is
     over a limit two windows in a row. Ordering and the restaurant, if they had a single instance alive,
     also get one when /monitor gives no data and the last answer did not show which service lost one.
  2. changeLBWeights: every instance that serves gets a weight (the eldest 1.0, the others an equal part
     of 1); the ones that must not get requests get 2.0, behind the end of the load balancer's walk.
  3. addInstances, one instance: the forecast of a service is over its response time two windows in a row.
     Code Challenge 2 did not have this rule; it comes after 1 and 2, because those are about now.
  4. removeInstance: a parked instance that has been read with no requests for 120 s (30 s after a second
     chance that failed), while another instance that callers know (it has answered requests) serves. The weights keep the callers away from
     it, so removing it costs no request.
Code Challenge 2 did not have rule 4 either. Ordering comes last in every rule, after the services it calls.
A dead payment or delivery proxy is handled as in the naive strategy: it gets a new instance only when it is
in the answer without an ACTIVE instance.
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
# The services a service calls (the dependencies of the RAMSES artifact's architecture_sla files). Ordering's
# response time includes theirs: while one of them is in trouble, ordering being slow says nothing about
# ordering, so its response time is not judged (the baseline's rule: a service waits while one it depends on
# is adapted).
CALLS = {"ORDERING-SERVICE": ("RESTAURANT-SERVICE", "PAYMENT-PROXY-SERVICE", "DELIVERY-PROXY-SERVICE")}
# Ordering's circuit breakers for the two proxies (ordering-service.properties in the config repository). As
# RAMSES sets them, a breaker opens only when 95 % of the calls take over 3 s, so behind a proxy that is slow
# ordering waits on every request, and /monitor with it: the strategy would see the fault half a minute late.
# Cut short, a breaker opens when half of the calls take longer than the proxy's limit, and ordering answers
# with its fallback (cash payment, take-away) at once; every 10 s one call tries the proxy again. Per setting:
# the value of the strategy, and RAMSES's own value.
BREAKERS = {"PAYMENT-PROXY-SERVICE": "payment", "DELIVERY-PROXY-SERVICE": "delivery"}
BREAKER_OF = "ORDERING-SERVICE"
SETTINGS = {"slowCallDurationThreshold": (None, "3000"),     # None: the proxy's response time limit
            "slowCallRateThreshold": ("50", "95"),
            "waitDurationInOpenState": ("10000", "90000")}
REFRESH = 60            # seconds after a changeProperty in which /monitor may be late or empty: ordering
                        # reloads its configuration then, which says nothing about the instances
WAIT_CALLED = 120       # seconds at most that ordering's response time is excused by a service it calls
MIN_REQUESTS = 5        # a window with fewer requests is not judged
PERSISTENCE = 2         # answers in a row that must show the same: over a limit, or nobody there who serves
PERIOD = 5              # seconds between two answers when /monitor answers at once
MAX_INSTANCES = 5       # per service
WAIT_LISTED = 60        # seconds an instance that was asked for gets to show up in /monitor
WAIT_SERVING = 120      # seconds it gets to answer its first requests
WAIT_REMOVED = 60       # seconds a removed instance gets to leave /monitor before it is removed again
QUIET = 30              # seconds after which every caller has read the registry again (Eureka's 30 s): a parked
                        # instance gets no second chance sooner, and one that had it goes after this long quiet
KEEP = 120              # seconds of that kind after which it is removed; until then it can get a second chance
                        # (one that had it and was still bad is removed after QUIET)
WAIT_CHANCE = 15        # seconds an instance with a second chance gets to show what it does
FAIR_SHARE = 0.25       # an instance with a smaller part of the requests does not show that another one is bad
LESS_AVAILABLE = 0.1    # "clearly worse" is an availability this much lower
SLOWER = 1.5            # or this many times the response time
ASIDE = 2.0             # load-balancer weight of an instance that must not get requests
TREND_WINDOWS = 3       # windows in a row the forecast looks back on
HORIZON = 50            # seconds the forecast looks ahead: what an instance needs from the request until it serves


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


def over_limits(name, window, timed=True):
    """Whether a window of this service is under its availability or above its response time.
    timed=False: the availability only."""
    (availability, response_time), (lowest, slowest) = quality(window), LIMITS[name]
    return availability < lowest or (timed and response_time is not None and response_time > slowest)


def clearly_worse(window, other):
    """Whether the first window is so much worse than the other one that the difference is no accident."""
    (availability, response_time), (their_availability, their_response_time) = quality(window), quality(other)
    return (availability <= their_availability - LESS_AVAILABLE
            or (response_time is not None and response_time >= SLOWER * their_response_time))


def forecast(trend):
    """The response time HORIZON seconds after the newest of these (seconds, response time) points, if it goes
    on rising as in the slowest of its rises from one point to the next. None unless it rose every time.
    The slowest rise, not a line through all points: one jump to another level must not look like a trend."""
    if len(trend) < TREND_WINDOWS:
        return None
    rises = []      # ms per second
    for (at, earlier), (then, later) in zip(trend, trend[1:]):
        if then <= at or later <= earlier:
            return None
        rises.append((later - earlier) / (then - at))
    return trend[-1][1] + min(rises) * HORIZON


class MyStrategy(Strategy):

    def __init__(self, exemplar):
        super().__init__(exemplar)
        self.clock = time.monotonic                     # seconds
        self.services = self.knowledge.analysis_data    # service name -> what is known about the service
        self.answers = 0                                # /monitor answers that have been seen
        self.blind = False                              # whether the newest round brought no data at all
        self.read = None                                # when the newest answer with data was looked at
        self.windows = 1                                # how many periods that answer's windows span
        self.changed = None                             # when the last changeProperty was planned
        self.breakers = None                            # ordering's circuit breakers: None as found, 0 cut short,
                                                        # 1 put back to RAMSES's own settings

    def analyze(self):
        """Brings self.services up to date with the newest /monitor answer. False as long as no answer has told
        anything: there is nothing to plan from."""
        history = self.knowledge.monitored_data.get("services") or []
        answer = history[-1] if len(history) > self.answers else {}     # no new answer: /monitor gave an error
        self.answers = len(history)
        # Nothing about any service: the probe could not list them. plan() goes by what the last answer said.
        self.blind = not any((answer.get(name) or {}).get("snapshot") for name in LIMITS)
        if not self.blind:
            # /monitor can take half a minute when a service is in trouble. The window since the answer before
            # is then as long as several: it counts as that many whole periods, so one such answer is enough
            # to act on. Not while ordering reloads its configuration: that lateness is of our own making.
            late = 0 if self.read is None else self.clock() - self.read
            reloading = self.changed is not None and self.clock() - self.changed < REFRESH
            self.windows = 1 if reloading else max(1, min(PERSISTENCE, int(late // PERIOD)))
            self.read = self.clock()
            first = not self.services
            # The services that call others last: they go by how those are in this same answer. Their place in
            # self.services also makes plan() help the services they call first.
            for name in sorted(LIMITS, key=lambda name: name in CALLS):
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
            "trend": [],                # (seconds, response time of the best instance) of the last windows
            "heading": 0,               # windows in a row in which the forecast was over the response time
            "asked": None,              # when an instance was asked for that is still on its way
            "before": set(),            # the instances that were known at that moment
            "weights": {},              # its load-balancer weights: what RAMSES had at first, then the planned ones
            "nobody": 0,                # answers in a row without an instance that serves
            "bad": 0,                   # windows in a row in which those that serve were over the limits together
            "chance": -WAIT_CHANCE,     # when a parked instance got a second chance that is still waited for
            "held": False,              # whether that wait was used in this row of bad windows: once only
            "gone": set()})             # instances that were removed and left the list: never taken back
        # Only its response time is excused (a slow proxy does not make ordering fail: the circuit breaker
        # answers with a fallback), and for WAIT_CALLED at most: a service that stays a little over its limit,
        # or that cannot get more instances, must not hide ordering for good.
        troubled = [called for called in CALLS.get(name, ()) if self.in_trouble(called)]
        if not troubled:
            service["troubled"] = None
        elif service.get("troubled") is None:
            service["troubled"] = self.clock()
        waits = bool(troubled) and self.clock() - service["troubled"] < WAIT_CALLED
        if waits != service.get("waits", False):
            print(f"[Analyze]\t{name}: " + (f"response time not judged while {', '.join(troubled)} in trouble"
                                            if waits else "judged again"))
        service["waits"] = waits
        service["implementation"] = answer.get("currentImplementationId") or service["implementation"]
        service["present"] = bool(answer)
        service["count"] = len(answer.get("instances") or [])
        # Until the strategy plans weights itself, RAMSES can have some of an earlier run.
        service["weights"] = service["weights"] or (answer.get("instanceConfig") or {}).get("loadBalancerWeights") or {}
        instances = service["instances"]
        for instance in instances.values():     # until this answer says something else
            instance.update(listed=False, active=False, alive=False, requests=0, failed=0, spent=0.0)

        for entry in answer.get("snapshot") or []:
            if entry["instanceId"] in service["gone"]:      # a list that lags behind the removal
                continue
            read = totals(entry)
            instance = instances.setdefault(entry["instanceId"], {
                "totals": read if first else None,  # there from the start: count from now on. Came later: from zero
                "answered": 0, "streak": 0, "parked": False,
                "removed": None,                    # when removeInstance was planned for it
                "trial": False,                     # it serves again on a second chance and has not shown yet
                "tried": False,                     # it had its second chance and was still bad: no other one
                "aside": 0.0,                       # when it was parked last
                "quiet": None})                     # since when it has been read with no requests
            count, failed, spent = since(instance["totals"], read) if read else (0, 0, 0.0)
            instance["totals"] = read or instance["totals"]     # a read without metrics keeps the old totals
            instance["answered"] += count
            active = entry.get("status") == "ACTIVE"
            # Alive also when the probe calls it unreachable and it still answers: a false alarm.
            instance.update(listed=True, requests=count, failed=failed, spent=spent,
                            active=active, alive=active or count > 0)
            if count >= MIN_REQUESTS:
                instance["streak"] = instance["streak"] + self.windows if over_limits(name, instance) else 0
            # A read without metrics says nothing about its requests: only a read with none starts the quiet.
            instance["quiet"] = None if not read or count else instance["quiet"] or self.clock()
        for instance in instances.values():
            if not instance["listed"]:
                instance["quiet"] = None

        # An instance that was removed and has left the list of RAMSES is forgotten, with its weight. An answer
        # without that list says nothing about it.
        if answer.get("instances"):
            for key in [key for key, instance in instances.items()
                        if instance["removed"] is not None and key not in answer["instances"]]:
                del instances[key]
                service["weights"].pop(key, None)
                service["gone"].add(key)

        # Park an instance that stays over the limits while a healthy one shows that it can be done better,
        # or while its replacement is ACTIVE. The replacement need not prove itself first: as long as a
        # caller does not know it yet, the parked instance is the only one that caller can reach, and the
        # load balancer takes it however high its weight.
        listed = [instance for instance in instances.values() if instance["listed"]]
        # The first window of an instance on its second chance is its trial. Still over the limits: parked
        # again at once, whatever the others do (next to a bad one it could not be parked otherwise), with
        # no further chance, and nothing is waited for any more.
        for key, instance in instances.items():
            if instance["trial"] and instance["requests"] >= MIN_REQUESTS:
                instance["trial"] = False
                if over_limits(name, instance, timed=not waits):
                    instance.update(parked=True, tried=True, aside=self.clock())
                    service["chance"] = -WAIT_CHANCE
                    print(f"[Analyze]\t{name}: {key} is parked again, quality {quality(instance)}")
        fair = max(MIN_REQUESTS, FAIR_SHARE * sum(instance["requests"] for instance in listed))
        healthy = [instance for instance in listed
                   if instance["alive"] and not instance["parked"]
                   and instance["requests"] >= fair and not over_limits(name, instance)]
        newcomers = [instance for key, instance in instances.items()
                     if service["asked"] is not None and key not in service["before"]
                     and instance["listed"] and instance["active"] and not instance["parked"]]
        for key, instance in instances.items():
            # For a newcomer only an instance that is bad alone: when the others that serve are over the limits
            # too, the service is overloaded, and parking would take capacity away.
            alone = not any(other is not instance and other["alive"] and not other["parked"] and other["streak"]
                            for other in listed)
            # While its response time is excused, only its availability lets a newcomer replace it. Next to a
            # sibling (clearly_worse) the slow service it calls is the same for both, so that rule stays.
            replaced = (alone and any(newcomer is not instance for newcomer in newcomers)
                        and (not waits or (instance["requests"] >= MIN_REQUESTS
                                           and over_limits(name, instance, timed=False))))
            if (not instance["parked"] and instance["requests"] >= MIN_REQUESTS
                    and instance["streak"] >= PERSISTENCE
                    and (replaced or any(clearly_worse(instance, other) for other in healthy))):
                instance.update(parked=True, aside=self.clock())
                print(f"[Analyze]\t{name}: {key} is parked, quality {quality(instance)}")
        # Better a bad instance than none: when nobody else has served for two answers in a row, the parked
        # ones serve again. One answer is not enough: the probe may have failed to read an instance once.
        # An instance that has not answered a request yet is nobody who serves: no caller may know it. The
        # replacement that is on its way is the one exception: it is waited for (WAIT_SERVING).
        serves = any(instance["alive"] and not instance["parked"] and instance["removed"] is None
                     and (instance["answered"] or any(instance is newcomer for newcomer in newcomers))
                     for instance in listed)
        service["nobody"] = 0 if serves else service["nobody"] + 1
        if service["nobody"] >= PERSISTENCE:
            for key, instance in instances.items():
                if instance["alive"] and instance["parked"] and instance["removed"] is None:
                    instance.update(parked=False, streak=0)
                    print(f"[Analyze]\t{name}: {key} serves again, no other instance is alive")

        # The service as a whole: what its instances that are not parked did together.
        whole = {key: sum(instance[key] for instance in listed if not instance["parked"])
                 for key in ("requests", "failed", "spent")}
        over = whole["requests"] >= MIN_REQUESTS and over_limits(name, whole, timed=not waits)
        # A second chance: when those that serve have been over the limits together for two windows, a parked
        # instance that was parked at least QUIET ago serves again (not sooner: it was bad a moment ago). Its fault may be gone, and it is there
        # already, while a new instance takes about a minute. So plan() asks for no instance until the weights
        # have arrived and a window has shown what it does (WAIT_CHANCE at most, once per row of bad windows).
        service["bad"] = service["bad"] + self.windows if over else 0
        service["held"] = service["held"] and over
        if service["bad"] >= PERSISTENCE:
            for key, instance in instances.items():
                if (instance["alive"] and instance["parked"] and instance["removed"] is None
                        and not instance["tried"] and self.clock() - instance["aside"] >= QUIET):
                    instance.update(parked=False, streak=0, trial=True)
                    if not service["held"]:
                        service.update(chance=self.clock(), held=True)
                    print(f"[Analyze]\t{name}: {key} serves again, a second chance: the others are over the limits")

        # Is the instance that was asked for still on its way?
        if service["asked"] is not None:
            new = [instance for key, instance in instances.items() if key not in service["before"]]
            patience = WAIT_SERVING if new else WAIT_LISTED
            if (any(instance["answered"] >= MIN_REQUESTS for instance in new)
                    or self.clock() - service["asked"] >= patience):
                service["asked"] = None         # it answers requests, or it will not come any more

        service["over"] = service["over"] + self.windows if service["asked"] is None and over else 0

        # Where the response time is heading. What counts is the best instance that serves: parking the others
        # makes the service as fast as that one and no faster, so when even it is on its way over the limit,
        # only another instance helps. A window that cannot be judged starts the series anew.
        best = min((quality(instance)[1] for instance in listed
                    if not instance["parked"] and instance["requests"] - instance["failed"] >= MIN_REQUESTS),
                   default=None)
        known = service["asked"] is None and best is not None and not waits
        service["trend"] = (service["trend"] + [(self.clock(), best)])[-TREND_WINDOWS:] if known else []
        ahead = forecast(service["trend"])
        service["heading"] = service["heading"] + 1 if ahead is not None and ahead > LIMITS[name][1] else 0

    def in_trouble(self, name):
        """Whether a service is over its limits or has an instance that is and was judged in this window,
        parked or not (the weights take a while to arrive). A dead proxy is no trouble here: ordering's circuit
        breaker answers without it, fast."""
        service = self.services.get(name)
        return bool(service) and bool(
            service["over"]
            or any(instance["listed"] and instance["requests"] >= MIN_REQUESTS and instance["streak"]
                   for instance in service["instances"].values()))

    def plan(self):
        """Puts the action that is needed first into knowledge.plan_data. False when none is needed."""
        # No data: a service has no instance left that is up. One that the last answer showed without a living
        # instance is that service. If there is none, it can be any that had a single instance alive.
        alive = {name: sum(instance["alive"] for instance in service["instances"].values())
                 for name, service in self.services.items()}
        known = any(service["present"] and not alive[name] for name, service in self.services.items())
        reloading = self.changed is not None and self.clock() - self.changed < REFRESH
        if self.breakers is None:                       # 0. before anything is wrong: ordering waits for no proxy
            print(f"[Plan]\t{BREAKER_OF}: its circuit breakers for the proxies are cut short")
            return self.breaker(0)
        early = None                                    # the first service whose forecast asks for an instance
        for name, service in self.services.items():     # 1. a service that needs an instance
            # An instance that is being removed does not count: it will be gone in a moment.
            active = any(instance["active"] and instance["removed"] is None
                         for instance in service["instances"].values())
            nobody = not active and (service["present"] or name not in OPTIONAL)
            unseen = self.blind and not known and name not in OPTIONAL and alive[name] < 2 and not reloading
            room = service["asked"] is None and service["implementation"] and service["count"] < MAX_INSTANCES
            # Not while an instance on its second chance is waited for: it may be all the service needs.
            free = self.clock() - service["chance"] >= WAIT_CHANCE
            if room and (nobody or unseen or (free and service["over"] >= PERSISTENCE)):
                why = "no instance is ACTIVE" if not active else "no data" if unseen else "over its limits"
                return self.one_more(name, why)
            if room and free and service["heading"] >= PERSISTENCE:
                early = early or name                   # what is wrong now, in any service, comes first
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
        if early:                                       # 3. a service that will need an instance
            return self.one_more(early, "heading for its limit")
        for name, service in self.services.items():     # 4. a parked instance that nobody calls any more
            instances = service["instances"]
            serving = any(instance["alive"] and not instance["parked"] and instance["requests"]
                          and instance["answered"] >= MIN_REQUESTS for instance in instances.values())
            for key, instance in instances.items():
                if (serving and instance["parked"] and instance["listed"]
                        and instance["quiet"] is not None
                        and self.clock() - instance["quiet"] >= (QUIET if instance["tried"] else KEEP)
                        and service["weights"].get(key) == ASIDE
                        and (instance["removed"] is None or self.clock() - instance["removed"] >= WAIT_REMOVED)):
                    print(f"[Plan]\t{name}: {key} is parked and no caller uses it any more, removed")
                    instance["removed"] = self.clock()
                    implementation, address = key.split("@")
                    host, port = address.rsplit(":", 1)
                    self.knowledge.plan_data = {"operation": "removeInstance", "parameters": {
                        "serviceImplementationName": implementation, "address": host, "port": int(port)}}
                    return True
        return False

    def breaker(self, which):
        """Plans the settings of ordering's circuit breakers: 0 cut short, 1 as RAMSES has them."""
        self.breakers = which
        self.changed = self.clock()
        self.knowledge.plan_data = {"operation": "changeProperty", "parameters": {"propertiesToChange": [
            {"serviceName": BREAKER_OF, "value": values[which] or str(LIMITS[name][1]),
             "propertyName": f"resilience4j.circuitbreaker.backends.{breaker}.{setting}"}
            for name, breaker in BREAKERS.items() for setting, values in SETTINGS.items()]}}
        return True

    def one_more(self, name, why):
        """Plans one more instance of a service. True: there is an action to execute."""
        service = self.services[name]
        print(f"[Plan]\t{name}: {why}, one more instance")
        service.update(asked=self.clock(), before=set(service["instances"]), over=0, trend=[], heading=0)
        self.knowledge.plan_data = {"operation": "addInstances", "parameters": {
            "serviceImplementationName": service["implementation"], "numberOfInstances": 1}}
        return True
