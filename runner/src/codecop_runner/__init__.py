"""codecop-runner: claims scan jobs from a CodeCop console and runs each in its own set of containers.

The worker (this package) is trusted: it holds the Docker socket and, for the length of a job, the job's secrets in
memory. It never imports code that parses repository content; that runs in the job image (the CodeCop CLI), in a
container with no secret and no route out except through the job's gateway.
"""

import os as _os

from . import formerly as _formerly

__version__ = "0.1.0"

_formerly.environ(_os.environ)     # QOPT_X stands in for an unset CODECOP_X (formerly.py)
