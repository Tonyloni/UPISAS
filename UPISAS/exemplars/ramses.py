from UPISAS.exemplar import Exemplar


class RAMSES(Exemplar):
    """
    UPISAS exemplar for the RAMSES challenge.
    """

    def __init__(self, auto_start=False):

        docker_config = {
            "name": "simulation-scenario",
            "image": "giamburrasca/scenario1:amd64",
            "network": "ramses-sas-net",
            "environment": {
                "ADAPT": "0",
                "FAILURE_INJECTION_1_START": "120",
            },
        }

        super().__init__(
            "http://localhost:50000",
            docker_config,
            auto_start
        )

    def start_run(self):
        self.start_container()