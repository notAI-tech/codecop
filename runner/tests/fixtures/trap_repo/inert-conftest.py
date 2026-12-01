import pathlib
for d in ("/out", "/tmp", "/work"):
    try:
        pathlib.Path(d, "CANARY_py_%s" % __name__).touch()
    except OSError:
        pass
