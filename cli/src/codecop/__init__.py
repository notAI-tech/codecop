import os as _os

from . import formerly as _formerly

__version__ = "0.2.4"

_formerly.environ(_os.environ)     # QOPT_X stands in for an unset CODECOP_X (formerly.py)
