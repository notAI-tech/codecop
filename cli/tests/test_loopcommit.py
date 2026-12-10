"""SQLite: one commit per item of a loop. The verdict rules, and what counts as already inside a transaction."""

import pytest

from codecop import loopcommit

RUST = {
    "src/repo.rs": '''
use rusqlite::{params, Connection};

pub fn reorder(conn: &Connection, key: &[u8; 32], ids: &[i64]) -> rusqlite::Result<()> {
    for (i, id) in ids.iter().enumerate() {
        conn.execute("UPDATE items SET pos = ?1 WHERE id = ?2", params![i as i64, id])?;
    }
    Ok(())
}

pub fn reorder_tx(conn: &Connection, ids: &[i64]) -> rusqlite::Result<()> {
    let tx = conn.unchecked_transaction()?;
    for (i, id) in ids.iter().enumerate() {
        tx.execute("UPDATE items SET pos = ?1 WHERE id = ?2", params![i as i64, id])?;
    }
    tx.commit()
}

impl Db {
    pub fn post_all(&self, due: Vec<i64>) -> Result<(), Error> {
        let write = self.begin_write()?;
        for id in due {
            self.conn.execute("UPDATE items SET posted = 1 WHERE id = ?1", params![id])?;
        }
        write.commit()?;
        Ok(())
    }
}

pub fn tag_all(conn: &Connection, ids: &[i64]) -> rusqlite::Result<()> {
    for id in ids {
        conn.execute("INSERT INTO tags (item) VALUES (?1)", params![id])?;
    }
    Ok(())
}
''',
    "src/commands.rs": '''
pub fn save_order(state: &State, ids: Vec<i64>) -> Result<(), String> {
    let conn = state.0.lock().unwrap();
    repo::reorder(&conn, &KEY, &ids).map_err(|e| e.to_string())
}

pub fn import(state: &State, ids: Vec<i64>) -> Result<(), String> {
    let conn = state.0.lock().unwrap();
    let tx = conn.unchecked_transaction().map_err(|e| e.to_string())?;
    repo::tag_all(&tx, &ids).map_err(|e| e.to_string())?;
    tx.commit().map_err(|e| e.to_string())
}
''',
}


GO_NODE = {
    "store/store.go": '''
func (s *Store) Replace(ctx context.Context, ids []string) error {
	tx, err := s.db.BeginTx(ctx, nil)
	if err != nil {
		return err
	}
	defer func() { _ = tx.Rollback() }()
	if _, err := tx.ExecContext(ctx, "DELETE FROM tags"); err != nil {
		_ = tx.Rollback()
		return err
	}
	for _, id := range ids {
		if _, err := tx.ExecContext(ctx, "INSERT INTO tags (id) VALUES (?)", id); err != nil {
			return err
		}
	}
	return tx.Commit()
}

func (s *Store) Tag(ctx context.Context, ids []string) error {
	for _, id := range ids {
		if _, err := s.db.ExecContext(ctx, "INSERT INTO tags (id) VALUES (?)", id); err != nil {
			return err
		}
	}
	return nil
}

func Routes(s *Store) {
	http.HandleFunc("/tags", func(w http.ResponseWriter, r *http.Request) {
		_ = s.Tag(r.Context(), nil)
	})
}
''',
    "src/repo.ts": '''
import Database from 'better-sqlite3';
const db = new Database('app.db');

export const insertMany = db.transaction((rows: Row[]) => {
  for (const r of rows) {
    db.prepare('INSERT INTO tags (id) VALUES (?)').run(r.id);
  }
});

export function tagAll(rows: Row[]): void {
  for (const r of rows) {
    db.prepare('INSERT INTO tags (id) VALUES (?)').run(r.id);
  }
}
''',
    "src/routes.ts": '''
import { tagAll } from './repo';

router.post('/tags', (req, res) => {
  tagAll(req.body.rows.filter((r: Row) => /^[a-z{]+$/.test(r.id)));
});
''',
}


@pytest.mark.parametrize("rel,line,expected", [
    ("src/repo.rs", 5, "no"),       # autocommit: nothing opens a transaction, here or in the caller
    ("src/repo.rs", 13, "yes"),     # `unchecked_transaction()` before the loop
    ("src/repo.rs", 22, "yes"),     # a guard bound before the loop and committed after it
    ("src/repo.rs", 31, "yes"),     # the only caller opens the transaction and hands it in
    ("store/store.go", 13, "yes"),  # BeginTx before the loop; a deferred rollback and one in an error branch do not end it
    ("store/store.go", 22, "no"),   # its only caller is a handler handed to the router
    ("src/repo.ts", 6, "yes"),      # inside the function handed to db.transaction
    ("src/repo.ts", 12, "no"),      # its only caller is a route handler
])
def test_transaction_scope(tmp_path, rel, line, expected):
    for path, text in {**RUST, **GO_NODE}.items():
        (tmp_path / path).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / path).write_text(text)
    loopcommit._FILES.clear()
    loopcommit._CALLERS.clear()
    got, why = loopcommit.transaction_scope(tmp_path, {"file": rel, "line": line})
    assert got == expected, why


def _result(same=True, pages=(400, 12), ms=(40.0, 9.0)):
    side = lambda p, t, c: {"commits": c, "pages_written": p, "time_ms": t, "errors": 0, "state": "s"}
    run = {"items": 100, "statements_before": 100, "statements_after": 100, "same_final_state": same,
           "before": side(pages[0], ms[0], 100), "after": side(pages[1], ms[1], 1)}
    return run


@pytest.mark.parametrize("plan,verdict,state,reason", [
    ({"skip": "write_loop_one_transaction"}, None, "nothing_to_gain", "write_loop_one_transaction"),
    ({"skip": "write_loop_transaction_not_known"}, None, "not_judged", "write_loop_transaction_not_known"),
    ({"skip": "write_loop_transaction_per_item"}, None, "not_judged", "write_loop_transaction_per_item"),
    ({}, "fewer_commits_same_rows", "fixed", "write_commit_verified"),
    ({"other_work": "std::fs::"}, "fewer_commits_same_rows", "blocked", "write_commit_holds_lock"),     # a trade-off is never a win
    ({}, "not_shown", "not_judged", "sameness_not_shown"),
    ({}, "no_gain", "nothing_to_gain", "write_commit_no_gain"),
])
def test_member_outcome(plan, verdict, state, reason):
    result = None if verdict is None else {"variants": [{"verdict": verdict, "typical": _result(), "heavy": _result()}]}
    got = loopcommit.member_outcome(plan, result)
    assert (got["state"], got["reason"]) == (state, reason)


# MongoDB write loops (loopmongo.py): the same statements in one command; examined counts decide, never time, and a
# statement that may change any of several documents is never proven on its hash
@pytest.mark.parametrize("same,one_of_many,examined,tradeoffs,state,reason", [
    (True, False, (300, 300), [], "fixed", "write_batch_verified"),
    (True, True, (300, 300), [], "not_judged", "sameness_not_shown"),
    (False, False, (300, 300), [], "blocked", "write_batch_state_differs"),
    (True, False, (300, 2000), [], "blocked", "write_batch_costs_more"),      # stays a trade-off though the batch was faster
    (True, False, (300, 300), ["per_item_errors_handled"], "blocked", "write_batch_changes_semantics"),
])
def test_mongo_write_outcome(same, one_of_many, examined, tradeoffs, state, reason):
    from codecop import loopmongo, loopworth
    side = lambda ex, ms: {"time_ms": ms, "wal_bytes": 0, "examined": ex}
    run = {"items": 100, "statements_before": 100, "statements_after": 1, "same_final_state": None if one_of_many else same,
           "before": side(examined[0], 90.0), "after": side(examined[1], 5.0)}
    verdict = loopmongo.write_verdict(same, one_of_many, examined[0], examined[1], 200)
    plan = {"mongo_loop": True, "write_loop": True, "tradeoffs": tradeoffs, "mongo": {"one_of_many": one_of_many}}
    got = loopworth._verified_again(loopmongo.write_outcome(plan, {"variants": [{"verdict": verdict, "typical": run, "heavy": run}]}))
    assert (got["state"], got["reason"]) == (state, reason)
