"""Bodies held in memory (kinds/resultset/bodies.py): what is a site, and that a size nobody stated is never a win."""

import textwrap

from codecop import expected
from codecop.kinds.resultset import bodies, measure as M

APP = textwrap.dedent('''
    import json
    import httpx
    from fastapi import UploadFile

    {cap}

    def _store(name: str, data: bytes) -> str:
        with open("/srv/files/" + name, "wb") as out:
            out.write(data)
        return name

    async def save(file: UploadFile):                 # read whole, copied unchanged one call away: the shape
        data = await file.read()
        return _store(file.filename, data)

    async def parse(file: UploadFile):                # parsed whole: nothing to stream
        data = await file.read()
        return json.loads(data)

    async def mirror(url: str, bucket):               # a download copied to object storage: the shape
        async with httpx.AsyncClient() as client:
            resp = await client.get(url)
        bucket.put_object(Key="k", Body=resp.content)

    def reply(chain, question):                       # `.content` of something that is not an HTTP response
        response = chain.invoke(question)
        return response.content
''')


def test_only_a_body_copied_to_a_sink_is_a_site_and_a_size_nobody_stated_is_never_a_win(tmp_path):
    st = {**M.SETTINGS, "runs": 1}
    seen = {}
    for name, cap in (("nocap", ""), ("cap", "MAX_UPLOAD_SIZE_MB = 40\nLIMIT = MAX_UPLOAD_SIZE_MB")):
        root = tmp_path / name
        root.mkdir()
        (root / "app.py").write_text(APP.format(cap=cap))
        sites = bodies.sites(root, {"python": ["app.py"]})
        assert [(s["function"], s["shape"], s["sink"]) for s in sites] == [("save", "upload_read", "file"),
                                                                           ("mirror", "download_content", "object_store")]
        resolver = expected.Resolver(root, tmp_path / (name + "-out"))
        f = bodies.judge("resultset", None, {**bodies.candidate(sites[0]), "id": "res1"}, st, resolver, bodies.Measurer(st, None))
        seen[name] = (f["outcome"]["state"], f["outcome"]["reason"], f["proof"]["sized_by"]["source"], f["proof"]["sameness"]["held"])
    assert seen["nocap"] == ("not_judged", "needs_production_fact", "default", True)        # a question, with the memory measured
    assert seen["cap"] == ("fixed", "verified", "code", True)                               # 40 MB stated by the code
