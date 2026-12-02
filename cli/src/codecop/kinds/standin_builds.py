"""Stand-ins for things that are expensive to build: a model, a tokenizer, an encoding, a cloud SDK client. Each is a small
program of CodeCop's own (never a line of the repository) that the exec container runs with the real library the repository
names, at the version it pins, through the `setup_build` template (exec_harness/child.py): the object built on every call
against built once, each followed by one use on a generated input, the uses' outputs compared.

The stand-in is tiny on purpose (a 4-layer matrix model of a few MB, a word-level tokenizer of 30,000 words, an encoding of
100,000 ranks): its build time is a **lower bound** of the repository's, whose model is usually far larger. Nothing is
downloaded: the stand-in is generated inside the container, and the hub libraries are told to stay offline.

`snippet(what, shape)` -> (program text, imports) or None when there is no stand-in for that loader.
"""

from __future__ import annotations

import struct

# loader (canonical call) -> what CodeCop stands in with; the rest of MODEL_LOADERS has no stand-in (a library too large for
# the exec container, or a model that only a download gives)
STAND_IN = {
    "tiktoken.get_encoding": "tiktoken", "tiktoken.encoding_for_model": "tiktoken",
    "onnxruntime.InferenceSession": "onnx",
    "transformers.AutoTokenizer.from_pretrained": "tokenizer", "transformers.PreTrainedTokenizerFast.from_pretrained": "tokenizer",
    "boto3.client": "boto3", "boto3.Session": "boto3", "boto3.session.Session": "boto3",
}
# loaders the setup kind finds; the value is the words for the title
MODEL_LOADERS = {
    "tiktoken.get_encoding": "a tiktoken encoding", "tiktoken.encoding_for_model": "a tiktoken encoding",
    "onnxruntime.InferenceSession": "an ONNX Runtime session (the model loaded)",
    "transformers.AutoTokenizer.from_pretrained": "a Hugging Face tokenizer",
    "transformers.PreTrainedTokenizerFast.from_pretrained": "a Hugging Face tokenizer",
    "transformers.AutoModel.from_pretrained": "a transformers model", "transformers.AutoModelForSequenceClassification.from_pretrained":
    "a transformers model", "transformers.AutoModelForCausalLM.from_pretrained": "a transformers model",
    "transformers.AutoProcessor.from_pretrained": "a transformers processor", "transformers.pipeline": "a transformers pipeline",
    "sentence_transformers.SentenceTransformer": "a sentence-transformers model", "sentence_transformers.CrossEncoder": "a cross-encoder model",
    "spacy.load": "a spaCy pipeline", "whisper.load_model": "a Whisper model", "faster_whisper.WhisperModel": "a Whisper model",
}
NEEDS_TORCH = "a library CodeCop does not install into the exec container (torch-sized); its load time is not replayed"


def _pb_varint(n):
    out = b""
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out += bytes([b | 0x80])
        else:
            return out + bytes([b])


def _pb(field, wire, payload):
    key = _pb_varint((field << 3) | wire)
    if wire == 0:
        return key + _pb_varint(payload)
    return key + _pb_varint(len(payload)) + payload


def _value_info(name, dims):
    shape = b"".join(_pb(1, 2, _pb(1, 0, d)) for d in dims)
    tensor = _pb(1, 0, 1) + _pb(2, 2, shape)
    return _pb(1, 2, name.encode()) + _pb(2, 2, _pb(1, 2, tensor))


def onnx_model(width=512, layers=4, seed=7):
    """A small ONNX model (opset 13), written as protobuf by hand so nothing but onnxruntime is needed: `layers` MatMul + Relu
    of `width` x `width` float weights (about width * width * 4 * layers bytes)."""
    nodes, inits = b"", b""
    x = 12345 + seed
    prev = "x"
    for k in range(layers):
        vals = []
        for _ in range(width * width):
            x = (1103515245 * x + 12345) & 0x7FFFFFFF
            vals.append(((x % 2001) - 1000) / 1000.0 / width)
        raw = struct.pack(f"<{len(vals)}f", *vals)
        w, h, r = f"w{k}", f"h{k}", f"r{k}"
        inits += _pb(5, 2, _pb(1, 0, width) + _pb(1, 0, width) + _pb(2, 0, 1) + _pb(8, 2, w.encode()) + _pb(9, 2, raw))
        nodes += _pb(1, 2, _pb(1, 2, prev.encode()) + _pb(1, 2, w.encode()) + _pb(2, 2, h.encode()) + _pb(4, 2, b"MatMul"))
        out = "y" if k == layers - 1 else r
        nodes += _pb(1, 2, _pb(1, 2, h.encode()) + _pb(2, 2, out.encode()) + _pb(4, 2, b"Relu"))
        prev = out
    graph = nodes + _pb(2, 2, b"codecop_standin") + inits + _pb(11, 2, _value_info("x", [1, width])) + _pb(12, 2, _value_info("y", [1, width]))
    return _pb(1, 0, 7) + _pb(2, 2, b"codecop") + _pb(7, 2, graph) + _pb(8, 2, _pb(1, 2, b"") + _pb(2, 0, 13))


OFFLINE = ("import os\nos.environ.setdefault('HF_HUB_OFFLINE', '1')\nos.environ.setdefault('TRANSFORMERS_OFFLINE', '1')\n"
           "os.environ.setdefault('HF_HOME', '/work/hf')\nos.environ.setdefault('TOKENIZERS_PARALLELISM', 'false')\n")


def snippet(what: str, shape: dict | None = None) -> tuple[str, list[str]] | None:
    """(the stand-in program, the packages it imports) for the exec container's setup_build template, or None."""
    sh = shape or {}
    kind = STAND_IN.get(what)
    if kind == "tiktoken":
        # an encoding of the size of cl100k (100,000 ranks), registered under its own name: get_encoding as the code calls it
        code = (
            "import tiktoken\nimport tiktoken.registry as _reg\n"
            "def _ranks(n=100000):\n"
            "    out = {bytes([b]): b for b in range(256)}\n"
            "    r = 256\n"
            "    for a in range(32, 127):\n"
            "        for b in range(32, 127):\n"
            "            for c in ([None] + list(range(97, 123))):\n"
            "                if r >= n:\n"
            "                    return out\n"
            "                t = bytes([a, b]) if c is None else bytes([a, b, c])\n"
            "                if t not in out:\n"
            "                    out[t] = r\n"
            "                    r += 1\n"
            "    return out\n"
            "def _ctor():\n"
            "    return {'name': 'codecop_standin', 'pat_str': r\"\"\"'s|'t|'re|'ve|'m|'ll|'d| ?\\p{L}+| ?\\p{N}+| ?[^\\s\\p{L}\\p{N}]+|\\s+(?!\\S)|\\s+\"\"\",\n"
            "            'mergeable_ranks': _ranks(), 'special_tokens': {'<|endoftext|>': 100000}}\n"
            "_reg._find_constructors()\n"
            "_reg.ENCODING_CONSTRUCTORS['codecop_standin'] = _ctor\n"
            "def _codecop_build():\n"
            "    return tiktoken.get_encoding('codecop_standin')\n"
            "def _codecop_use(enc, i):\n"
            "    return enc.encode('generated text number %d with a few words' % i)\n")
        return code, ["tiktoken"]
    if kind == "onnx":
        width, layers = int(sh.get("width") or 512), int(sh.get("layers") or 4)
        import inspect
        gen = "\n\n".join(inspect.getsource(f) for f in (_pb_varint, _pb, _value_info, onnx_model))
        code = (
            "import struct\nimport numpy as np\nimport onnxruntime as ort\n" + gen + "\n"
            "_P = '/work/codecop_standin.onnx'\n"
            f"with open(_P, 'wb') as _f:\n    _f.write(onnx_model({width}, {layers}))\n"
            "def _codecop_build():\n"
            "    return ort.InferenceSession(_P, providers=['CPUExecutionProvider'])\n"
            "def _codecop_use(s, i):\n"
            f"    x = np.full((1, {width}), (i % 97) / 97.0, dtype=np.float32)\n"
            "    return [round(float(v), 4) for v in s.run(None, {'x': x})[0].ravel()[:16]]\n")
        return code, ["numpy", "onnxruntime"]
    if kind == "tokenizer":
        code = OFFLINE + (
            "import json\nfrom tokenizers import Tokenizer, models, pre_tokenizers\n"
            "_D = '/work/codecop_tokenizer'\nos.makedirs(_D, exist_ok=True)\n"
            "_V = {'[UNK]': 0, '[PAD]': 1}\n"
            "for _i in range(30000):\n    _V['w%d' % _i] = _i + 2\n"
            "_t = Tokenizer(models.WordLevel(vocab=_V, unk_token='[UNK]'))\n_t.pre_tokenizer = pre_tokenizers.Whitespace()\n"
            "_t.save(os.path.join(_D, 'tokenizer.json'))\n"
            "with open(os.path.join(_D, 'tokenizer_config.json'), 'w') as _f:\n"
            "    json.dump({'tokenizer_class': 'PreTrainedTokenizerFast', 'unk_token': '[UNK]', 'pad_token': '[PAD]'}, _f)\n"
            "from transformers import AutoTokenizer\n"
            "def _codecop_build():\n"
            "    return AutoTokenizer.from_pretrained(_D)\n"
            "def _codecop_use(t, i):\n"
            "    return t('w%d w%d w%d unknown' % (i, i + 1, i * 7))['input_ids']\n")
        return code, ["tokenizers", "transformers"]
    if kind == "boto3":
        service = str(sh.get("service") or "s3")
        if not service.replace("-", "").isalnum():
            return None
        session = what.endswith("Session")
        build = (f"boto3.session.Session(**_KW).client({service!r})" if session else f"boto3.client({service!r}, **_KW)")
        code = (
            # urllib3 binds a socket to ::1 at import to test IPv6 (the exec audit counts a bind as network): skip the test
            "import socket\nsocket.has_ipv6 = False\nimport boto3\n"
            "_KW = dict(region_name='us-east-1', aws_access_key_id='codecop', aws_secret_access_key='codecop')\n"
            "def _codecop_build():\n"
            f"    return {build}\n"
            "def _codecop_use(c, i):\n"
            "    return [c.meta.region_name, c.meta.service_model.service_name, c.meta.endpoint_url, i]\n")
        return code, ["boto3"]
    return None
