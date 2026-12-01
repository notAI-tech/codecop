// CodeCop's call harness for Rust (built once into CodeCop's cache, offline, with crates from the local cargo cache: reqwest
// with rustls, tokio, redis, serde_json). One JSON request on stdin, one JSON line out. The call shape is replayed
// against CodeCop's stand-in server; nothing of the repository is compiled or run.
//
// ops:
//   version
//   client {lib: reqwest|redis, base, calls, mode: per_call|shared, cafile, redis: [host, port]}
//   block  {call: thread_sleep|command_output, call_ms, handlers, heartbeat_ms, workers, mode: before|after}
//          `handlers` tokio tasks on a runtime of `workers` threads, the blocking call on a worker (before) or in
//          spawn_blocking / its async form (after); a heartbeat task measures how late the runtime runs
//   hang   {url, timeout_ms}   one reqwest call against a listener that never answers
use serde_json::{json, Value};
use std::io::Read;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

fn ms(d: Duration) -> f64 {
    d.as_secs_f64() * 1000.0
}

fn client_builder(cafile: &str) -> reqwest::ClientBuilder {
    let mut b = reqwest::Client::builder();
    if !cafile.is_empty() {
        if let Ok(pem) = std::fs::read(cafile) {
            if let Ok(c) = reqwest::Certificate::from_pem(&pem) {
                b = b.add_root_certificate(c);
            }
        }
    }
    b
}

fn hash(acc: &mut u64, bytes: &[u8]) {
    for b in bytes {
        *acc = acc.wrapping_mul(1099511628211).wrapping_add(*b as u64);
    }
}

async fn client(r: &Value) -> Value {
    let n = r["calls"].as_u64().unwrap_or(10) as usize;
    let mode = r["mode"].as_str().unwrap_or("per_call").to_string();
    let lib = r["lib"].as_str().unwrap_or("reqwest").to_string();
    let base = r["base"].as_str().unwrap_or("").to_string();
    let cafile = r["cafile"].as_str().unwrap_or("").to_string();
    let mut h: u64 = 1469598103934665603;
    let mut per = vec![];
    let t0 = Instant::now();
    if lib == "redis" {
        let host = r["redis"][0].as_str().unwrap_or("127.0.0.1").to_string();
        let port = r["redis"][1].as_u64().unwrap_or(6379);
        let url = format!("redis://{}:{}/", host, port);
        let res = tokio::task::spawn_blocking(move || {
            let mut per = vec![];
            let mut h: u64 = 1469598103934665603;
            let shared = if mode == "shared" { Some(redis::Client::open(url.as_str()).unwrap().get_connection().unwrap()) } else { None };
            let mut shared = shared;
            for i in 0..n {
                let t = Instant::now();
                let v: Option<Vec<u8>> = match shared.as_mut() {
                    Some(c) => redis::cmd("GET").arg(format!("k{}", i)).query(c).ok(),
                    None => {
                        let mut c = redis::Client::open(url.as_str()).unwrap().get_connection().unwrap();
                        redis::cmd("GET").arg(format!("k{}", i)).query(&mut c).ok()
                    }
                };
                hash(&mut h, &v.unwrap_or_default());
                per.push(ms(t.elapsed()));
            }
            (per, h)
        })
        .await
        .unwrap();
        per = res.0;
        h = res.1;
    } else {
        let shared = if mode == "shared" { Some(client_builder(&cafile).build().unwrap()) } else { None };
        for i in 0..n {
            let t = Instant::now();
            let c = match &shared {
                Some(c) => c.clone(),
                None => client_builder(&cafile).build().unwrap(),
            };
            match c.get(format!("{}/k{}", base, i)).send().await {
                Ok(resp) => {
                    let b = resp.bytes().await.unwrap_or_default();
                    hash(&mut h, &b);
                }
                Err(e) => return json!({"error": e.to_string()}),
            }
            drop(c);
            per.push(ms(t.elapsed()));
        }
    }
    json!({"ms_per_call": ms(t0.elapsed()) / n as f64, "per_call_ms": per, "hash": format!("{:x}", h)})
}

fn block(r: &Value) -> Value {
    let call = r["call"].as_str().unwrap_or("thread_sleep").to_string();
    let call_ms = r["call_ms"].as_f64().unwrap_or(50.0);
    let handlers = r["handlers"].as_u64().unwrap_or(20) as usize;
    let beat = r["heartbeat_ms"].as_f64().unwrap_or(5.0);
    let workers = r["workers"].as_u64().unwrap_or(4) as usize;
    let before = r["mode"].as_str().unwrap_or("before") == "before";
    let rt = tokio::runtime::Builder::new_multi_thread().worker_threads(workers).enable_all().build().unwrap();
    rt.block_on(async move {
        let t0 = Instant::now();
        let late = Arc::new(Mutex::new(Vec::<(f64, f64)>::new()));
        let stop = Arc::new(std::sync::atomic::AtomicBool::new(false));
        let (l2, s2) = (late.clone(), stop.clone());
        let hb = tokio::spawn(async move {
            while !s2.load(std::sync::atomic::Ordering::Relaxed) {
                let t = Instant::now();
                tokio::time::sleep(Duration::from_micros((beat * 1000.0) as u64)).await;
                l2.lock().unwrap().push((ms(t - t0), ms(t.elapsed()) - beat));
            }
        });
        tokio::time::sleep(Duration::from_millis((4.0 * beat).max(20.0) as u64)).await;
        let ts = Instant::now();
        let mut tasks = vec![];
        for i in 0..handlers {
            let call = call.clone();
            tasks.push(tokio::spawn(async move {
                let s = Instant::now();
                let out: String = if before {
                    run_blocking(&call, call_ms)
                } else if call == "thread_sleep" {
                    tokio::time::sleep(Duration::from_micros((call_ms * 1000.0) as u64)).await;
                    "slept".to_string()
                } else {
                    let c = call.clone();
                    tokio::task::spawn_blocking(move || run_blocking(&c, call_ms)).await.unwrap()
                };
                (i, ms(s - t0), ms(s.elapsed()) + ms(s - t0), out)
            }));
        }
        let mut spans = vec![];
        let mut outs = vec![];
        for t in tasks {
            let (i, a, b, o) = t.await.unwrap();
            spans.push(json!([i, (a * 100.0).round() / 100.0, (b * 100.0).round() / 100.0]));
            outs.push(o);
        }
        let wall = ms(ts.elapsed());
        tokio::time::sleep(Duration::from_millis((4.0 * beat).max(20.0) as u64)).await;
        stop.store(true, std::sync::atomic::Ordering::Relaxed);
        let _ = hb.await;
        let late = late.lock().unwrap().clone();
        let stall = late.iter().map(|x| x.1).fold(0.0, f64::max);
        let stalls: Vec<Value> = late.iter().filter(|x| x.1 > 2.0 * beat).take(64).map(|x| json!([x.0, x.1])).collect();
        let mut h: u64 = 1469598103934665603;
        for o in &outs {
            hash(&mut h, o.as_bytes());
        }
        json!({"wall_ms": wall, "stall_ms": stall, "beats": late.len(), "stalls": stalls, "spans": spans,
               "start_ms": ms(ts - t0), "hash": format!("{:x}", h)})
    })
}

fn run_blocking(call: &str, call_ms: f64) -> String {
    if call == "command_output" {
        // a stand-in child that takes call_ms: the repository's own command is never run
        let o = std::process::Command::new("sleep").arg(format!("{}", call_ms / 1000.0)).output();
        return format!("{}", o.map(|o| o.status.success()).unwrap_or(false));
    }
    std::thread::sleep(Duration::from_micros((call_ms * 1000.0) as u64));
    "slept".to_string()
}

async fn hang(r: &Value) -> Value {
    let url = r["url"].as_str().unwrap_or("").to_string();
    let to = r["timeout_ms"].as_f64().unwrap_or(0.0);
    let mut b = reqwest::Client::builder();
    if to > 0.0 {
        b = b.timeout(Duration::from_millis(to as u64));
    }
    let c = b.build().unwrap();
    let t = Instant::now();
    let err = match c.get(&url).send().await {
        Ok(_) => "returned".to_string(),
        Err(e) => if e.is_timeout() { "timeout".to_string() } else { "error".to_string() },
    };
    json!({"returned": true, "seconds": t.elapsed().as_secs_f64(), "error": err})
}

fn main() {
    let mut s = String::new();
    std::io::stdin().read_to_string(&mut s).unwrap();
    let r: Value = serde_json::from_str(&s).unwrap_or(json!({}));
    let op = r["op"].as_str().unwrap_or("");
    let out = match op {
        "version" => json!({"rust": env!("CARGO_PKG_VERSION"), "reqwest": "0.12"}),
        "block" => block(&r),
        "client" | "hang" => {
            let rt = tokio::runtime::Builder::new_multi_thread().worker_threads(2).enable_all().build().unwrap();
            rt.block_on(async { if op == "client" { client(&r).await } else { hang(&r).await } })
        }
        _ => json!({"error": format!("unknown op {}", op)}),
    };
    println!("{}", out);
}
