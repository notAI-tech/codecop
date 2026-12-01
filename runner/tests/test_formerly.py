"""The fallbacks for names from before the rename (formerly qopt): read, never written."""

from codecop_runner import config, docker, formerly


def test_old_environment_variable_stands_in_for_an_unset_or_empty_new_one():
    env = {"QOPT_RUNNER_MAX_JOBS": "1", "CODECOP_RUNNER_CPU_BUDGET": "", "QOPT_RUNNER_CPU_BUDGET": "6",
           "CODECOP_RUNNER_DISK_BUDGET_GB": "150", "QOPT_RUNNER_DISK_BUDGET_GB": "999"}
    cfg = config.load(path=formerly.OLD_DEFAULT_CONFIG.with_name("does-not-exist.toml"), env=env)
    assert (cfg.max_jobs, cfg.cpu_budget, cfg.disk_budget_gb) == (1, 6.0, 150.0), "the new name wins when both are set"
    assert "CODECOP_RUNNER_MAX_JOBS" not in env, "the caller's mapping is not changed"


def test_old_labels_are_selected_and_read_under_the_new_names():
    assert formerly.old_labels({"codecop": "1", "codecop.runner": "7.abc"}) == {"qopt": "1", "qopt.runner": "7.abc"}
    assert formerly.old_labels({"other": "x"}) is None
    got = formerly.with_new_labels({"qopt": "1", "qopt.runner": "7.abc", "qopt.role": "state"})
    assert got["codecop.runner"] == "7.abc" and got["codecop.role"] == "state" and got["codecop"] == "1"


class FakeDocker(docker.Docker):
    def __init__(self, objects):
        super().__init__()
        self.objects = objects          # name -> labels

    def _labelled(self, kind, labels):
        return [n for n, lab in self.objects.items() if all(lab.get(k) == v if v else k in lab for k, v in labels.items())]

    def inspect(self, name, kind="container"):
        return {"Labels": self.objects[name]} if name in self.objects else None


def test_objects_labelled_before_the_rename_are_found_and_their_state_volume_kept():
    d = FakeDocker({"new": {"codecop": "1", "codecop.runner": "k"}, "old": {"qopt": "1", "qopt.runner": "k"},
                    "other": {"qopt": "1", "qopt.runner": "someone-else"}})
    assert sorted(d.labelled("volume", {"codecop": "1", "codecop.runner": "k"})) == ["new", "old"]
    assert d.labels_of("volume", "old")["codecop.runner"] == "k"


def test_a_prove_command_from_an_older_console_runs_as_codecop():
    assert formerly.command(["qopt", "bench", "--out", "/out"]) == ["codecop", "bench", "--out", "/out"]
    assert formerly.command(["codecop", "bench"]) == ["codecop", "bench"]
