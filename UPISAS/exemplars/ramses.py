import platform

from UPISAS.exemplar import Exemplar


class RAMSES(Exemplar):
    """
    RAMSES exemplar. RAMSES itself and the interface (python interface/interface.py, port 50000) are started
    separately; this class only starts the scenario container of the code challenge: the load generator and
    whatever goes wrong in the scenario. ADAPT=0 keeps RAMSES's own planner off.

    environment adds settings of the scenario container to that, for example {"FAILURE_INJECTION": "N"}
    for a run in which the container itself breaks nothing.
    """

    def __init__(self, auto_start=False, container_name="simulation-scenario", environment=None):
        arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "amd64"
        docker_config = {
            "name": container_name,
            "image": f"giamburrasca/scenario1:{arch}",
            "network": "ramses-sas-net",
            "environment": {"ADAPT": "0", **(environment or {})},
        }
        super().__init__("http://localhost:50000", docker_config, auto_start)

    def start_run(self):
        self.start_container()
