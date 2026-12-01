// CodeCop's regex harness for Rust's `regex` crate (and `fancy-regex` when the request names it). One JSON request on
// stdin, JSON lines on stdout (see run_python.py). Runs only the pattern and strings it is given; it builds nothing
// from the repository. Built once per toolchain into CodeCop's cache with `cargo build --offline`.
use serde_json::{json, Value};
use std::io::{Read, Write};
use std::time::Instant;

enum Rx {
    Std(regex::Regex),
    Fancy(fancy_regex::Regex),
}

fn emit(v: Value) {
    let mut o = std::io::stdout();
    writeln!(o, "{}", v).ok();
    o.flush().ok();
}

fn build(p: &str, flags: &str, mode: &str, engine: &str) -> Result<Rx, String> {
    let mut f = String::new();
    for c in flags.chars() {
        if "imsxU".contains(c) {
            f.push(c);
        }
    }
    let mut pat = if f.is_empty() { p.to_string() } else { format!("(?{}){}", f, p) };
    if mode == "full" {
        pat = format!("^(?:{})$", pat);
    }
    if engine == "fancy" {
        fancy_regex::Regex::new(&pat).map(Rx::Fancy).map_err(|e| e.to_string())
    } else {
        regex::Regex::new(&pat).map(Rx::Std).map_err(|e| e.to_string())
    }
}

fn caps_std(c: &regex::Captures<'_>) -> Value {
    let m = c.get(0).unwrap();
    let mut o = vec![json!(m.start()), json!(m.end())];
    for g in 1..c.len().min(21) {
        o.push(match c.get(g) { Some(x) => json!([x.start(), x.end()]), None => Value::Null });
    }
    Value::Array(o)
}

// fancy-regex changed its Captures type between versions: a macro reads either one
macro_rules! caps_fancy {
    ($c:expr) => {{
        let c = $c;
        let m = c.get(0).unwrap();
        let mut o = vec![json!(m.start()), json!(m.end())];
        for g in 1..c.len().min(21) {
            o.push(match c.get(g) { Some(x) => json!([x.start(), x.end()]), None => Value::Null });
        }
        Value::Array(o)
    }};
}

fn run(rx: &Rx, mode: &str, s: &str, take: usize) -> Value {
    match rx {
        Rx::Std(r) => match mode {
            "bool" => json!(r.is_match(s)),
            "count" => {
                if take > 0 { json!(r.find_iter(s).take(take).count()) } else { json!(r.find_iter(s).count()) }
            }
            "match" => match r.captures(s) { Some(c) if c.get(0).unwrap().start() == 0 => caps_std(&c), _ => Value::Null },
            "full" | "search" => match r.captures(s) { Some(c) => caps_std(&c), None => Value::Null },
            _ => Value::Array(r.captures_iter(s).take(50).map(|c| caps_std(&c)).collect()),
        },
        Rx::Fancy(r) => match mode {
            "bool" => json!(r.is_match(s).unwrap_or(false)),
            "count" => {
                let it = r.find_iter(s).filter_map(|x| x.ok());
                if take > 0 { json!(it.take(take).count()) } else { json!(it.count()) }
            }
            "match" => match r.captures(s) { Ok(Some(c)) if c.get(0).unwrap().start() == 0 => caps_fancy!(&c), _ => Value::Null },
            "full" | "search" => match r.captures(s) { Ok(Some(c)) => caps_fancy!(&c), _ => Value::Null },
            _ => Value::Array(r.captures_iter(s).filter_map(|x| x.ok()).take(50).map(|c| caps_fancy!(&c)).collect()),
        },
    }
}

fn count(v: &Value, mode: &str) -> Value {
    match v {
        Value::Number(_) | Value::Bool(_) => v.clone(),
        Value::Array(a) if mode == "all" => json!(a.len()),
        Value::Null => json!(0),
        _ => json!(1),
    }
}

fn main() {
    let mut buf = String::new();
    std::io::stdin().read_to_string(&mut buf).ok();
    let req: Value = match serde_json::from_str(&buf) { Ok(v) => v, Err(e) => { emit(json!({"error": "request", "detail": e.to_string()})); return; } };
    let op = req["op"].as_str().unwrap_or("");
    if op == "version" {
        emit(json!({"engine": "rust-regex", "version": option_env!("CODECOP_REGEX_VERSIONS").unwrap_or("")}));
        return;
    }
    let pattern = req["pattern"].as_str().unwrap_or("");
    let flags = req["flags"].as_str().unwrap_or("");
    let mode = req["mode"].as_str().unwrap_or("search");
    let engine = req["module"].as_str().unwrap_or("regex");
    let take = req["take"].as_u64().unwrap_or(0) as usize;
    let inputs: Vec<String> = req["inputs"].as_array().map(|a| a.iter().map(|x| x.as_str().unwrap_or("").to_string()).collect()).unwrap_or_default();
    let t0 = Instant::now();
    let rx = match build(pattern, flags, mode, engine) { Ok(r) => r, Err(e) => { emit(json!({"error": "compile", "detail": e.chars().take(200).collect::<String>()})); return; } };
    let compile_ms = t0.elapsed().as_nanos() as f64 / 1e6;
    let runs = req["runs"].as_u64().unwrap_or(3) as usize;
    let budget = req["budget_ms"].as_f64().unwrap_or(1000.0);
    match op {
        "time" => {
            for (i, s) in inputs.iter().enumerate() {
                let mut ms = vec![];
                let mut res = Value::Null;
                let mut stop = false;
                for _ in 0..runs {
                    let t = Instant::now();
                    res = run(&rx, mode, s, take);
                    let e = t.elapsed().as_nanos() as f64 / 1e6;
                    ms.push(e);
                    if e > budget { stop = true; break; }
                }
                emit(json!({"i": i, "len": s.len(), "ms": ms, "n": count(&res, mode)}));
                if stop { emit(json!({"stopped": i})); return; }
            }
        }
        "results" => {
            let o: Vec<Value> = inputs.iter().map(|s| run(&rx, mode, s, take)).collect();
            emit(json!({"results": o}));
        }
        "compile" => {
            let n = req["n"].as_u64().unwrap_or(200) as usize;
            let s = inputs.get(0).cloned().unwrap_or_default();
            let (mut both, mut only) = (vec![], vec![]);
            for _ in 0..runs.max(1) {
                let t = Instant::now();
                for _ in 0..n { if let Ok(x) = build(pattern, flags, mode, engine) { run(&x, mode, &s, take); } }
                both.push(t.elapsed().as_nanos() as f64 / 1e6 / n as f64);
                let t = Instant::now();
                for _ in 0..n { run(&rx, mode, &s, take); }
                only.push(t.elapsed().as_nanos() as f64 / 1e6 / n as f64);
            }
            emit(json!({"compile_ms": compile_ms, "per_call_compiled_each_ms": both, "per_call_precompiled_ms": only}));
        }
        _ => emit(json!({"error": "op"})),
    }
}
