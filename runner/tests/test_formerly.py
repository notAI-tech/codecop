"""The fallbacks for names from before the rename (formerly qopt): read, never written."""

from codecop_runner import docker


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


