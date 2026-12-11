"""The llm kind's verdict rules: an output limit warns only by what a cut reply does next, and nothing is ever a fix."""

from __future__ import annotations

import textwrap

import pytest

from codecop import kinds
from codecop.kinds import llm as K
from codecop.kinds.llm import extract, node_extract, prompt as P

PY = '''
import json
from openai import OpenAI
client = OpenAI()

def ask(q):
    r = client.chat.completions.create(model="gpt-4o-mini", max_tokens={cap}, messages=[{{"role": "user", "content": q}}])
{after}
'''
CASES = [
    ("parsed, no handler", 800, "    return json.loads(r.choices[0].message.content)", {"limit_fails"}),
    ("parsed, handler raises", 800, "    try:\n        return json.loads(r.choices[0].message.content)\n    except ValueError:\n        raise", {"limit_fails"}),
    ("parsed, falls back", 800, "    try:\n        return json.loads(r.choices[0].message.content)\n    except ValueError:\n        return {}", {"limit_default"}),
    ("text used", 800, "    return r.choices[0].message.content", {"limit_cut"}),
    ("short limit, text used", 20, "    return r.choices[0].message.content", set()),
    ("why it stopped is read", 800, "    if r.choices[0].finish_reason == 'length':\n        raise RuntimeError\n    return r.choices[0].message.content", set()),
    ("reply handed back", 800, "    return r", set()),
    ("text and why it stopped handed back", 800, "    return r.choices[0].message.content, r.choices[0].finish_reason", set()),
]


def _rules(sites):
    st = K.settings_of({"json_from_text": False})     # these tables are the limit, cache and reasoning rules
    out = set()
    for s in sites:
        msgs = s.pop("_msgs")
        s["cache"], s["need"] = P.measure(msgs), K._need(s.pop("_schema", None), msgs, st)
        out |= {r for r, _ in K._rules(s, st) if not (r.startswith("limit_") and K._roomy(s, st))}
    return out


SCHEMA_PY = '''
import json
from openai import OpenAI
client = OpenAI()
SCHEMA = {{"type": "object", "properties": {{"ok": {{"type": "boolean"}}, "items": {items}}}}}

def ask(q):
    r = client.chat.completions.create(model="gpt-4o-mini", max_tokens={cap}, messages=[{{"role": "user", "content": q}}],
                                       response_format={{"type": "json_schema", "json_schema": {{"name": "x", "schema": SCHEMA}}}})
    return json.loads(r.choices[0].message.content)
'''


@pytest.mark.parametrize("items,cap,want", [
    ('{"type": "array", "maxItems": 3, "items": {"type": "string"}}', 800, set()),          # room to spare: counted, not flagged
    ('{"type": "array", "maxItems": 3, "items": {"type": "string"}}', 150, {"limit_fails"}),  # tight
    ('{"type": "array", "maxItems": 3, "items": {"type": "string"}}', 200, set()),   # a small reply: 1.25x its estimate is room
    ('{"type": "array", "items": {"type": "string"}}', 4000, {"limit_fails"}),               # open-ended: no bound
    ('{"type": "array", "items": {"type": "string"}, "description": "Short tags. Max. 5."}', 800, set()),  # bound in its description
])
def test_output_limit_with_room_is_not_flagged(tmp_path, items, cap, want):
    (tmp_path / "app.py").write_text(SCHEMA_PY.format(items=items, cap=cap))
    assert _rules(extract.python_sites(tmp_path, ["app.py"])) == want


EXAMPLE_PY = '''
import json
from openai import OpenAI
client = OpenAI()

def ask(q):
    r = client.chat.completions.create(model="gpt-4o-mini", max_tokens={cap}, messages=[
        {{"role": "system", "content": {prompt!r}}}, {{"role": "user", "content": q}}])
    return json.loads(r.choices[0].message.content)
'''


@pytest.mark.parametrize("prompt,cap,want", [
    ('Reply only with JSON: {"sentiment": "positive" | "negative", "topics": ["..."], "reply": "<string>"} (topics: max 5)', 1024, set()),
    ('Reply only with JSON: {"sentiment": "positive" | "negative", "topics": ["..."], "reply": "<string>"}', 4000, {"limit_fails"}),  # no bound
    ("Reply only with JSON: {'ok': true/false, 'reason': 'string|null'}", 300, set()),
    ("Reply only with JSON: {'ok': true/false, 'reason': 'string|null'}", 60, {"limit_fails"}),      # tight
    ("Return only JSON with fields reply, name, instructions. Use reply (max 1500 characters). "
     "Max lengths: name 120, instructions 16000.", 4096, {"limit_fails"}),      # field sizes add up
])
def test_output_limit_room_from_prompt_json_example(tmp_path, prompt, cap, want):
    (tmp_path / "app.py").write_text(EXAMPLE_PY.format(cap=cap, prompt=prompt))
    assert _rules(extract.python_sites(tmp_path, ["app.py"])) == want


@pytest.mark.parametrize("name,cap,after,want", CASES, ids=[c[0] for c in CASES])
def test_output_limit_warns_by_consequence_python(tmp_path, name, cap, after, want):
    (tmp_path / "app.py").write_text(PY.format(cap=cap, after=after))
    assert _rules(extract.python_sites(tmp_path, ["app.py"])) == want


TS = '''
import OpenAI from "openai";
const client = new OpenAI();
export async function ask(q: string) {
  const r = await client.chat.completions.create({ model: "gpt-4o-mini", max_tokens: 800, messages: [{ role: "user", content: q }] });
  %s
}
'''


@pytest.mark.parametrize("after,want", [
    ("return JSON.parse(r.choices[0].message.content!);", {"limit_fails"}),
    ("try { return JSON.parse(r.choices[0].message.content!); } catch { return null; }", {"limit_default"}),
    ("try { return JSON.parse(r.choices[0].message.content!); } catch (e) { throw e; }", {"limit_fails"}),
    ("if (r.choices[0].finish_reason === 'length') throw new Error('cut'); return r.choices[0].message.content;", set()),
])
def test_output_limit_warns_by_consequence_ts(tmp_path, after, want):
    (tmp_path / "app.ts").write_text(TS % after)
    assert _rules(node_extract.ts_sites(tmp_path, ["app.ts"])) == want


GO = '''package app

import (
	"context"
	"encoding/json"

	openai "github.com/sashabaranov/go-openai"
)

func Ask(ctx context.Context, c *openai.Client, q string) (map[string]any, error) {
	var out map[string]any
	r, err := c.CreateChatCompletion(ctx, openai.ChatCompletionRequest{Model: "gpt-4o-mini", MaxTokens: 800,
		Messages: []openai.ChatCompletionMessage{{Role: openai.ChatMessageRoleUser, Content: q}}})
	if err != nil {
		return nil, err
	}
	%s
}
'''


@pytest.mark.parametrize("after,want", [
    ("if err := json.Unmarshal([]byte(r.Choices[0].Message.Content), &out); err != nil {\n\t\treturn nil, err\n\t}\n\treturn out, nil", {"limit_fails"}),
    ("_ = json.Unmarshal([]byte(r.Choices[0].Message.Content), &out)\n\treturn out, nil", {"limit_default"}),
    ("if r.Choices[0].FinishReason == openai.FinishReasonLength {\n\t\treturn nil, ctx.Err()\n\t}\n\t"
     "return map[string]any{\"text\": r.Choices[0].Message.Content}, nil", set()),
])
def test_output_limit_warns_by_consequence_go(tmp_path, after, want):
    from codecop.kinds.llm import go_extract
    (tmp_path / "app.go").write_text(GO % after)
    assert _rules(go_extract.go_sites(tmp_path, ["app.go"])) == want


RS = '''
use serde_json::{json, Value};
async fn ask(client: &reqwest::Client, q: &str) -> anyhow::Result<Plan> {
    let body = json!({"model": "gpt-4o-mini", "max_tokens": 800, "messages": [{"role": "user", "content": q}]});
    let r: Value = client.post("https://api.openai.com/v1/chat/completions").json(&body).send().await?.json().await?;
    let text = r["choices"][0]["message"]["content"].as_str().unwrap_or_default();
    %s
}
'''


@pytest.mark.parametrize("after,want", [
    ("Ok(serde_json::from_str(text)?)", {"limit_fails"}),
    ("Ok(serde_json::from_str(text).unwrap_or_default())", {"limit_default"}),
    ("if r[\"choices\"][0][\"finish_reason\"] == \"length\" { anyhow::bail!(\"cut\") }\n    Ok(serde_json::from_str(text)?)", set()),
])
def test_output_limit_warns_by_consequence_rust(tmp_path, after, want):
    from codecop.kinds.llm import rust_extract
    (tmp_path / "app.rs").write_text(RS % after)
    assert _rules(rust_extract.rust_sites(tmp_path, ["app.rs"])) == want


JAVA = {"Provider.java": "package ai;\npublic interface Provider { String generate(String system, String user); }\n",
        "Claude.java": """package ai;
import com.anthropic.client.AnthropicClient;
import com.anthropic.models.messages.*;
public class Claude implements Provider {
    private final AnthropicClient client;
    public String generate(String system, String user) {
        Message m = client.messages().create(MessageCreateParams.builder().model("claude-3-haiku-20240307").maxTokens(800L)
                .system(system).addUserMessage(user).build());
        return m.content().get(0).text().get().text();
    }
}
""", "Tags.java": """package ai;
public class Tags {
    private final Provider provider;
    public Map<String, Object> tags(String text) throws Exception {
        String reply = provider.generate("Return JSON only.", text);
        %s
    }
}
"""}


@pytest.mark.parametrize("after,want", [
    # a caller of a wrapper reached through the repository's interface parses its text with no handler: fails at a cut
    ("return new ObjectMapper().readValue(reply, Map.class);", {"limit_fails"}),
])
def test_output_limit_warns_by_consequence_java(tmp_path, after, want):
    from codecop.kinds.llm import java_extract
    for name, src in JAVA.items():
        (tmp_path / name).write_text(src % after if "%s" in src else src)
    assert _rules([s for s in java_extract.java_sites(tmp_path, list(JAVA)) if s.get("via")]) == want


def test_findings_are_flags_and_cache_is_a_cost_harm(tmp_path):
    assert "cost" in kinds.HARMS
    big = "Rules. " * 1200
    (tmp_path / "app.py").write_text(textwrap.dedent(f'''
        from anthropic import Anthropic
        client = Anthropic()
        RULES = {big!r}
        def answer(user_name, q):
            return client.messages.create(model="claude-sonnet-5-5", max_tokens=16000,
                                          system=f"User: {{user_name}}\\n" + RULES, messages=[{{"role": "user", "content": q}}])
    '''))
    from codecop.kinds import pipeline
    k = kinds.get("llm")
    sites = pipeline.raw_sites(tmp_path, {"python": ["app.py"]}, ["llm"])["llm"]
    ctx = kinds.Context(root=tmp_path, out_dir=tmp_path, kind="llm", by_lang={"python": ["app.py"]})
    found = k.verify(ctx, k.rules(ctx, sites))
    assert {f["rule"] for f in found} == {"cache_order"}
    assert all(f["outcome"]["state"] == "not_judged" and f["status"] == "unverified" for f in found)
    assert all(f["harm"] == "cost" and f["tags"]["evidence"] == "read from code" for f in found)


def test_timeout_and_retry_findings_are_flags_with_ranked_options(tmp_path):
    """Timeouts and retries (timeouts.py): flags read from code (not_judged), a correctness harm of their own words, 2-3
    ranked options with one recommended; a client whose defaults are not known is counted, never flagged."""
    (tmp_path / "app.py").write_text(textwrap.dedent('''
        import time, requests
        from openai import OpenAI
        client = OpenAI()
        def ask(q):
            for attempt in range(3):
                try:
                    return client.chat.completions.create(model="gpt-4.1", max_tokens=500, messages=[{"role": "user", "content": q}])
                except Exception:
                    time.sleep(1)
        def ask_raw(q):
            r = requests.post("https://api.openai.com/v1/chat/completions", json={"model": "gpt-4.1", "max_tokens": 500,
                              "messages": [{"role": "user", "content": q}]})
            return r.json()["choices"][0]["message"]["content"]
    '''))
    from codecop.kinds import pipeline
    k = kinds.get("llm")
    sites = pipeline.raw_sites(tmp_path, {"python": ["app.py"]}, ["llm"])["llm"]
    ctx = kinds.Context(root=tmp_path, out_dir=tmp_path, kind="llm", by_lang={"python": ["app.py"]})
    found = [f for f in k.verify(ctx, k.rules(ctx, sites)) if f["rule"].startswith(("timeout_", "retry_"))]
    assert {f["rule"] for f in found} == {"timeout_none", "retry_stacked", "retry_unsafe"}
    stacked = next(f for f in found if f["rule"] == "retry_stacked")
    assert stacked["llm"]["attempts"] == 9      # 3 own attempts x the SDK's 3
    for f in found:
        assert f["outcome"]["state"] == "not_judged" and f["outcome"]["reason"] == f"llm.{f['rule']}_flag_only"
        assert f["harm"] == "correctness" and kinds.harm_words("llm", "correctness", f["rule"]) != kinds.HARM_WORDS["correctness"]
        opts = f["fix"]["options"]
        assert 2 <= len(opts) <= 3 and sum(o["recommended"] for o in opts) == 1


WRAPPED_PY = '''
import json
from openai import OpenAI
client = OpenAI()

def complete(*, messages, max_tokens):
    r = client.chat.completions.create(model="gpt-4o-mini", max_tokens=max_tokens, messages=list(messages))
{wrapper}

def ask(q):
    out = complete(messages=[{{"role": "system", "content": "Answer briefly."}}, {{"role": "user", "content": q}}], max_tokens=800)
    return out["answer"]
'''


@pytest.mark.parametrize("wrapper,want", [
    # the wrapper checks why the reply stopped and hands back the reason: its callers are covered
    ("    if r.choices[0].finish_reason != 'stop':\n        raise RuntimeError\n    return json.loads(r.choices[0].message.content), r.choices[0].finish_reason", set()),
    # the wrapper parses with no handler: a cut reply fails there, whatever the caller does next
    ("    return json.loads(r.choices[0].message.content), r.choices[0].finish_reason", {"limit_fails"}),
])
def test_output_limit_checked_in_a_wrapper_counts_for_its_callers(tmp_path, wrapper, want):
    (tmp_path / "app.py").write_text(WRAPPED_PY.format(wrapper=wrapper))
    sites = [s for s in extract.python_sites(tmp_path, ["app.py"]) if s.get("via")]
    assert sites and _rules(sites) == want


def test_model_calls_in_a_language_not_read_are_counted(tmp_path):
    from codecop.kinds.llm import unread
    (tmp_path / "llm.rb").write_text('require "openai"\nclient = OpenAI::Client.new\n')
    (tmp_path / "db.rb").write_text('require "pg"\n')
    (tmp_path / "Llm.java").write_text('package llm;\nimport com.openai.client.OpenAIClient;\n')
    found = unread.count(tmp_path, ["llm.rb", "db.rb", "Llm.java"])
    assert set(found) == {"ruby"} and found["ruby"]["files"] == 1 and "Ruby 1 file" in unread.line(found)   # Java has a reader
    assert unread.count(tmp_path, ["llm.rb"], read=unread.READ | {"ruby"}) == {}     # a reader for Ruby: no longer counted


@pytest.mark.parametrize("cap,after,first", [
    (800, "    return r.choices[0].message.content", "raise_cap"),        # a short cap reads as short by design
    (4000, "    return r.choices[0].message.content", "continue"),       # long free text of unknown size
    (800, "    return json.loads(r.choices[0].message.content)", "raise_cap"),
])
def test_limit_fix_options_contract(tmp_path, cap, after, first):
    """fix.options (run_bundle.schema.json findings[].fix.options): ranked, one recommended, `fix` is that one, and the
    hand-off numbers them; the shape the console and the API read."""
    import json
    from pathlib import Path
    (tmp_path / "app.py").write_text(PY.format(cap=cap, after=after))
    from codecop.kinds import pipeline
    k = kinds.get("llm")
    sites = pipeline.raw_sites(tmp_path, {"python": ["app.py"]}, ["llm"])["llm"]
    ctx = kinds.Context(root=tmp_path, out_dir=tmp_path, kind="llm", by_lang={"python": ["app.py"]})
    f = next(x for x in k.verify(ctx, k.rules(ctx, sites)) if x["rule"].startswith("limit_"))
    opts = f["fix"]["options"]
    schema = json.loads((Path(__file__).parents[2] / "schemas" / "run_bundle.schema.json").read_text())
    item = schema["$defs"]["finding"]["properties"]["fix"]["properties"]["options"]["items"] if "finding" in schema.get("$defs", {}) else None
    assert [o["recommended"] for o in opts].count(True) == 1 and opts[0]["recommended"] and opts[0]["id"] == first
    assert f["fix"]["change"] == first and f["fix"]["after"] == opts[0]["after"]
    assert len({o["id"] for o in opts}) == len(opts) >= 2
    if item:
        assert all(set(o) <= set(item["properties"]) and set(item["required"]) <= set(o) for o in opts)
    assert "Apply option 1" in k.handoff({**f, "finding": "LM-001"})
    # check and doubts (findings[].check, findings[].doubts): every finding carries the rule's question; doubts as the schema has them
    props = schema["$defs"]["finding"]["properties"]
    assert isinstance(f["check"], str) and f["check"] and isinstance(f["doubts"], list)
    assert all(set(d) == set(props["doubts"]["items"]["required"]) for d in f["doubts"])


@pytest.mark.parametrize("rule,doubt,want", [
    ("timeout_none", False, "high"),
    ("timeout_none", True, "medium"),        # a real pattern with a named doubt: shown, with what to check
    ("limit_cut", True, "low"),              # a low signal (experimental rule) wins over medium
])
def test_worth_medium_is_high_with_a_named_doubt(rule, doubt, want):
    from codecop.kinds.llm import doubts, worth
    f = {"rule": rule, "llm": {"rule": rule}, "severity": "low", "site": {"file": "app/x.py", "line": 1},
         "heat": {"basis": [{"code": "http_route"}]}, "doubts": []}
    if doubt:
        doubts.add_doubt(f, "c", "why", "check")
    assert worth.assess(f)["level"] == want


LOOPS_PY = '''
from openai import OpenAI, AsyncOpenAI
client = OpenAI()
aclient = AsyncOpenAI()

async def label_all(items):
    out = []
    for item in items:
        r = await aclient.chat.completions.create(model="gpt-4.1", messages=[{"role": "user", "content": item}])
        out.append(r.choices[0].message.content)
    return out

async def refine(draft, rounds):
    for _ in range(rounds):
        r = await aclient.chat.completions.create(model="gpt-4.1", messages=[{"role": "user", "content": draft}])
        draft = r.choices[0].message.content
    return draft

def embed_all(texts):
    return [client.embeddings.create(model="text-embedding-3-small", input=t).data[0].embedding for t in texts]

def ask(q):
    return client.chat.completions.create(model="gpt-4.1", messages=[{"role": "user", "content": q}])

async def handler(q):
    return ask(q)
'''


def test_llm_loop_rules_flag_and_claim(tmp_path):
    """Independent turns are flagged, a turn that reads the previous reply is not; one text per embeddings request and a
    sync client reached from async code are flagged; every finding is a flag; the calls kind sees the lines as claimed."""
    from codecop.kinds.llm import batching as BT
    (tmp_path / "app.py").write_text(LOOPS_PY)
    lines = LOOPS_PY.split("\n")
    at = lambda text: next(i + 1 for i, x in enumerate(lines) if text in x)      # noqa: E731 -- 1-based line of text
    loop = lambda text, kind, over: [{"hop": 0, "file": "app.py", "line": at(text), "kind": kind, "over": over, "vars": [],  # noqa: E731
                                      "form": "for-each", "path": None}]
    sites = [
        {"id": "a", "file": "app.py", "line": at("r = await aclient") , "language": "python", "api": "openai_chat",
         "function": "label_all", "loop_context": loop("for item in items", "per-item", "items")},
        {"id": "b", "file": "app.py", "line": at("draft, rounds") + 2, "language": "python", "api": "openai_chat",
         "function": "refine", "loop_context": loop("for _ in range(rounds)", "fixed", "range(rounds)")},
        {"id": "c", "file": "app.py", "line": at("embeddings.create"), "language": "python", "api": "embeddings", "output": "media",
         "function": "embed_all", "loop_context": loop("embeddings.create", "per-item", "texts")},
        {"id": "d", "file": "app.py", "line": at("return client.chat"), "language": "python", "api": "openai_chat", "function": "ask"},
    ]
    cands, _ = BT.candidates(sites, dict(BT.SETTINGS), tmp_path)
    got = {(c["rule"], c["line"]) for c in cands}
    assert ("serial_calls", at("for item in items")) in got
    assert not any(c["line"] == at("for _ in range(rounds)") for c in cands)      # each turn reads the last reply
    assert ("embed_one_by_one", at("embeddings.create")) in got
    assert ("sync_in_async", at("return ask(q)")) in got
    k = kinds.get("llm")
    for c in cands:
        f = BT.finding(k, c, dict(BT.SETTINGS), tmp_path)
        assert f["outcome"]["state"] == "not_judged" and f["outcome"]["reason"] == f"llm.{c['rule']}_flag_only"
        assert sum(o["recommended"] for o in f["fix"]["options"]) == 1
    claimed = BT.claimed_lines(tmp_path, sites, {})
    assert ("app.py", at("return ask(q)")) in claimed and ("app.py", at("for item in items")) in claimed
    # a measured finding beats a flag: the calls kind keeps a loop it replays, and leaves the flag one it cannot
    from codecop.kinds.calls import measurable
    assert measurable({"scenario": "calls_in_loop", "replay": True, "independent": True})
    assert not measurable({"scenario": "calls_in_loop", "replay": True, "independent": False})
    assert not measurable({"scenario": "blocking_in_async", "replay": False})


@pytest.mark.parametrize("message,limit,want", [
    ("budget reached: $0.10 of the run budget $50.00 is left, less than one call needs", False, "budget"),
    ("not started: it needs $1.15 and $0.40 of the run budget is left", False, "budget"),
    ("not asked: the agent's usage limit stopped this run", True, "usage limit"),
    # a call that failed is said as failed, never as the budget (the money was there; asked again or counted apart)
    ("claude run failed (error_max_structured_output_retries): None", False, "failed: structured output retries"),
    ("claude did not finish within 1800s", False, "failed: timed out"),
])
def test_llm_agent_stop_reason(message, limit, want):
    from codecop.agent import AgentError, UsageLimitError
    from codecop.kinds.llm import ask as AK
    assert AK.stop_reason(UsageLimitError(message) if limit else AgentError(message)) == want
