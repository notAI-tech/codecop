"""The callee table of the loop kind: library calls whose cost grows with what a request carries (decode, parse, serialise,
hash, compress), or that are slow by design (password hashing).

name -> {family: body | text | file (the expect key it is sized by), input: the payload family (payloads.py), lib: the
import a harness needs ('' for the standard library), light: replayed by CodeCop's own child process at level a (heavy
ones wait for the exec image; heavy.RUNNABLE ones run in the exec container), releases_gil: True | False | None (not
known: measured)}. A `pixels` row is sized by the image's pixel count (image_pixels).
"""

from __future__ import annotations

SIZE_KEY = {"body": "body_bytes", "text": "text_chars", "file": "file_bytes", "pixels": "image_pixels", "fixed": ""}


def _row(family, inp, lib="", light=True, gil=None, out=""):
    return {"family": family, "input": inp, "lib": lib, "light": light, "releases_gil": gil, "out": out}


CODECS: dict[str, dict] = {
    # decode and encode of a body or field
    "base64.b64decode": _row("body", "base64"), "base64.b64encode": _row("body", "bytes"),
    "base64.urlsafe_b64decode": _row("body", "base64"), "base64.urlsafe_b64encode": _row("body", "bytes"),
    "base64.decodebytes": _row("body", "base64"), "base64.encodebytes": _row("body", "bytes"),
    "binascii.a2b_base64": _row("body", "base64"), "binascii.b2a_base64": _row("body", "bytes"),
    "binascii.hexlify": _row("body", "bytes"), "binascii.unhexlify": _row("body", "hex"),
    "bytes.fromhex": _row("body", "hex"),
    # JSON
    "json.loads": _row("body", "json", gil=False), "json.load": _row("body", "json", gil=False),
    "json.dumps": _row("body", "object", gil=False),
    # hashing
    "hashlib.sha256": _row("body", "bytes", gil=True), "hashlib.sha1": _row("body", "bytes", gil=True),
    "hashlib.sha512": _row("body", "bytes", gil=True), "hashlib.md5": _row("body", "bytes", gil=True),
    "hashlib.blake2b": _row("body", "bytes", gil=True), "hashlib.sha3_256": _row("body", "bytes", gil=True),
    "hmac.new": _row("body", "bytes", gil=True),
    # compression
    "zlib.compress": _row("body", "bytes", gil=True), "zlib.decompress": _row("body", "zbytes", gil=True),
    "gzip.compress": _row("body", "bytes", gil=True), "gzip.decompress": _row("body", "gzbytes", gil=True),
    "bz2.compress": _row("body", "bytes", gil=True), "bz2.decompress": _row("body", "bz2bytes", gil=True),
    "lzma.compress": _row("body", "bytes", gil=True), "lzma.decompress": _row("body", "xzbytes", gil=True),
    # tables and documents
    "csv.reader": _row("body", "csv", gil=False), "csv.DictReader": _row("body", "csv", gil=False),
    "yaml.safe_load": _row("body", "yaml", lib="yaml", gil=False), "yaml.load": _row("body", "yaml", lib="yaml", gil=False),
    "xml.etree.ElementTree.fromstring": _row("body", "xml", gil=False),
    # validation of a body (a stand-in model of the body's size: the repository's own model is not run at this level)
    "pydantic.BaseModel.model_validate": _row("body", "object", lib="pydantic", gil=False),
    "pydantic.BaseModel.model_validate_json": _row("body", "json", lib="pydantic", gil=False),
    "pydantic.TypeAdapter.validate_python": _row("body", "object", lib="pydantic", gil=False),
    "pydantic.TypeAdapter.validate_json": _row("body", "json", lib="pydantic", gil=False),
    # password hashing: slow by design, the cost factor is the code's or the library's default
    "bcrypt.hashpw": _row("fixed", "password", lib="bcrypt", gil=True), "bcrypt.checkpw": _row("fixed", "password", lib="bcrypt", gil=True),
    "passlib.bcrypt.hash": _row("fixed", "password", lib="bcrypt", gil=True),
    "passlib.bcrypt.verify": _row("fixed", "password", lib="bcrypt", gil=True),
    # heavy: listed for discovery; PIL.Image.open is measured in the exec container (heavy.py), the rest in a later slice
    "PIL.Image.open": _row("pixels", "image", lib="PIL", light=False), "pypdf.PdfReader": _row("file", "pdf", lib="pypdf", light=False),
    "bs4.BeautifulSoup": _row("text", "html", lib="bs4", light=False), "pandas.read_csv": _row("file", "csv", lib="pandas", light=False),
    "tiktoken.Encoding.encode": _row("text", "text", lib="tiktoken", light=False),
    "openpyxl.load_workbook": _row("file", "xlsx", lib="openpyxl", light=False),
}
# methods resolved by attribute name on a value of a known class (pydantic models are the repository's own classes)
PYDANTIC_METHODS = {"model_validate": "pydantic.BaseModel.model_validate", "model_validate_json": "pydantic.BaseModel.model_validate_json"}
ADAPTER_METHODS = {"validate_python": "pydantic.TypeAdapter.validate_python", "validate_json": "pydantic.TypeAdapter.validate_json"}
PASSLIB_METHODS = {"hash": "passlib.bcrypt.hash", "verify": "passlib.bcrypt.verify"}
# the fix's words per call
FIX_WORDS = {"thread": "await asyncio.to_thread({call}, ...)",
             "process": "await loop.run_in_executor(process_pool, {call}, ...)   # a ProcessPoolExecutor made once at start-up"}


def size_key(name: str) -> str:
    return SIZE_KEY.get((CODECS.get(name) or {}).get("family", "body"), "body_bytes")
