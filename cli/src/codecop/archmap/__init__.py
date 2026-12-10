"""Architecture map: what the system does when something triggers it, built from the inventory (no model, no cost).

model.py  the file (`archmap.json`) and ids        base.py    entry points, stores, links, what fills a store
forms.py  records from statements (number, decision, formula), views and SQL functions replaced by their query
export.py one line per thing, clauses, code path; the audit rows                  cli.py     `codecop arch ...`
slice.py  values worked out in code, split into steps (parsed)    reduce.py  steps to clauses or checked sentences (model)
cite.py   the checks of a model's claim against its lines         mcp.py     find / who / before, CLI and MCP tools
"""
