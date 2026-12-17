"""Stage a pinned comparison in a disposable volume, using only installed dependencies."""
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
import uuid

from .. import exec as X
from . import settings as settings_of, stage
from .run import container_args


@contextmanager
def prepared(root, base, profile, settings, head):
    rt = X.runtime()
    st = settings_of(settings)
    if not rt or head.get("volume") != stage.volume_of(root, st):
        yield None
        return
    st["runtime"] = X.policy(Path(root))["settings"]["runtime"]
    with TemporaryDirectory() as tmp:
        repo = Path(tmp).resolve()
        commit, why = stage.source_tree({"repo": str(Path(root).resolve()), "ref": base}, repo)
        app = (repo / (profile.get("app_dir") or "")).resolve()
        if why or not commit or commit != base or not app.is_relative_to(repo):
            yield None
            return
        found = stage.lockfile(repo, str(app.relative_to(repo)))
        if not found:
            yield None
            return
        source, manager = found
        keep, size, _ = stage.files(source, st)
        if size > int(st["stage_max_mb"]) << 20:
            yield None
            return
        key = stage.lock_key(source, manager, st, keep)
        if key != head.get("key"):
            yield None
            return

        # The base process never mounts the persistent head volume. Only this
        # offline copy command sees it, read-only, without running project code.
        volume = "codecop-before-" + uuid.uuid4().hex
        if stage._sh([rt, "volume", "create", "--label", "codecop=1", "--label", "codecop.role=sandbox", volume], 60).returncode:
            yield None
            return
        try:
            if not stage.copy(rt, volume, key, source, keep, st)[0]:
                yield None
                return
            dest = f"/cache/w-{key}"
            mount = stage._vol_arg(rt, head["volume"], ro=True).replace(":/cache", ":/head")
            args = container_args(rt, st, volume) + ["-v", mount, str(st["image"]), "cp", "-R", f"/head/w-{key}/node_modules", dest]
            rc, _, _ = X._detached(rt, args, volume + "-deps", 300)
            if rc:
                yield None
                return
            yield dict(ok=True, volume=volume, key=key, dir=dest, app=str(Path(dest) / app.relative_to(source)), manager=manager)
        finally:
            stage._sh([rt, "volume", "rm", volume], 60)
