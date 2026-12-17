from codecop.proofs import backend_trace, change


SERVICE = '''
fn handler() {
    let report = read().await?;
    Ok(Json(report))
}
async fn read() {
    let inputs = load(scope).await?;
    let items = collect(&window, &inputs, mode)?;
    let totals = items.summary(&window);
    Report { all: totals.all }
}
fn collect(window: &Window, data: &Rows, mode: Mode) -> Result<Group> {
    let mut users = vec![User::default(); 10];
    for row in data.mobile.iter().flatten() {
        let Some(key) = slot(row.ts, row.bucket, row.minute) else { continue; };
        users[idx].add(sensor, key, row.ts);
    }
    Ok(Group { users, })
}
struct User { times: HashSet<Date> }
impl User {
    fn add(&mut self, sensor: usize, (time, minute): (Date, u8), ts: i64) {
        self.times.insert(time);
    }
}
impl Group {
    fn summary(&self, win: &Window) -> Summary {
        let all = self.metrics(win);
        Summary { all: all.to_json() }
    }
    fn metrics(&self, win: &Window) -> Counts {
        let mut count = Counts::new(win);
        for index in members {
            count.record(&self.users[index], false);
        }
        count
    }
}
impl Counts {
    fn record(&mut self, user: &User, flag: bool) {
        for &t in &user.times {
            *self.bins.entry(t).or_default() += 1;
        }
    }
    fn to_json(&self) -> Output {
        Output { series: self.bins.iter().map(|(key, &total)| Row {
            date: key.to_string(), total,
        }).collect() }
    }
}
async fn load(scope: Scope) -> Rows {
    let mobile = async {
        let sql = format!(r#"SELECT id,
toDate(sent) AS bucket
FROM messages
WHERE channel = 'private'"#);
        let rows = client.query(&sql).fetch().await?;
        Ok(Some(rows))
    };
    let (mobile, other) = tokio::join!(mobile, other);
    Rows { mobile: available(mobile, "mobile") }
}
'''


def test_histogram_from_joined_source(tmp_path):
    change.git(tmp_path, "init", "-q")
    file = tmp_path / "lib.rs"

    def trace(code, branch="all"):
        file.write_text(code)
        return backend_trace.trace(tmp_path, "lib.rs", 2, ["samples[].total"],
                                   collection="series", branches=(branch,))

    rows = trace(SERVICE)
    assert any(s["kind"] == "query" and s["confidence"] == "inferred" for s in rows)
    labels = {s["label"] for s in rows}
    assert {"series[].total ← Counts.bins", "User.times is a set", "messages"} <= labels
    assert "private" not in str(rows)
    table, = [s for s in rows if s["kind"] == "table"]
    assert SERVICE.splitlines()[table["line"] - 1] == "FROM messages"
    assert not any(s["kind"] == "query" for s in trace(SERVICE, "some"))
    for old, new in (("join!(mobile, other)", "join!(other, mobile)"),
                     ("self.times.insert", "self.unrelated.insert"),
                     ("HashSet", "Vec"), ("+= 1", "+= 3"),
                     ("&sql", "&another"), ("data.mobile", "data.other")):
        assert not any(s["kind"] == "query" for s in trace(SERVICE.replace(old, new))), old
