-- COR-210: record every committed change of the pods, for the checks "at every commit".
-- Installed on each controller's state.db. The triggers only insert into the check's own table.
PRAGMA busy_timeout = 10000;
BEGIN IMMEDIATE;
CREATE TABLE cor210_audit (seq INTEGER PRIMARY KEY AUTOINCREMENT, t INTEGER, tbl TEXT, op TEXT,
    instance TEXT, generation INTEGER, allocated_at INTEGER, state TEXT, status TEXT, machine TEXT, num INTEGER);

CREATE TRIGGER cor210_alloc_i AFTER INSERT ON allocation BEGIN
  INSERT INTO cor210_audit (t, tbl, op, instance, generation, allocated_at, state, status, machine)
  VALUES (CAST(ROUND((julianday('now') - 2440587.5) * 86400000.0) AS INTEGER), 'alloc', 'i',
          NEW.instance, NEW.generation, NEW.allocated_at, NEW.state, NEW.status, NEW.machine);
END;
CREATE TRIGGER cor210_alloc_u AFTER UPDATE ON allocation BEGIN
  INSERT INTO cor210_audit (t, tbl, op, instance, generation, allocated_at, state, status, machine)
  VALUES (CAST(ROUND((julianday('now') - 2440587.5) * 86400000.0) AS INTEGER), 'alloc', 'u',
          NEW.instance, NEW.generation, NEW.allocated_at, NEW.state, NEW.status, NEW.machine);
END;
CREATE TRIGGER cor210_alloc_d AFTER DELETE ON allocation BEGIN
  INSERT INTO cor210_audit (t, tbl, op, instance, generation, allocated_at, state, status, machine)
  VALUES (CAST(ROUND((julianday('now') - 2440587.5) * 86400000.0) AS INTEGER), 'alloc', 'd',
          OLD.instance, OLD.generation, OLD.allocated_at, OLD.state, OLD.status, OLD.machine);
END;

CREATE TRIGGER cor210_detail_i AFTER INSERT ON pod_detail BEGIN
  INSERT INTO cor210_audit (t, tbl, op, instance, generation, allocated_at, status, num)
  VALUES (CAST(ROUND((julianday('now') - 2440587.5) * 86400000.0) AS INTEGER), 'detail', 'i',
          NEW.instance, NEW.generation, NEW.allocated_at, NEW.status, NEW.ready_since);
END;
CREATE TRIGGER cor210_detail_u AFTER UPDATE ON pod_detail BEGIN
  INSERT INTO cor210_audit (t, tbl, op, instance, generation, allocated_at, status, num)
  VALUES (CAST(ROUND((julianday('now') - 2440587.5) * 86400000.0) AS INTEGER), 'detail', 'u',
          NEW.instance, NEW.generation, NEW.allocated_at, NEW.status, NEW.ready_since);
END;

CREATE TRIGGER cor210_hold_i AFTER INSERT ON rollout_traffic_hold BEGIN
  INSERT INTO cor210_audit (t, tbl, op, instance, generation, allocated_at)
  VALUES (CAST(ROUND((julianday('now') - 2440587.5) * 86400000.0) AS INTEGER), 'hold', 'i',
          NEW.instance, NEW.generation, NEW.allocated_at);
END;
CREATE TRIGGER cor210_hold_d AFTER DELETE ON rollout_traffic_hold BEGIN
  INSERT INTO cor210_audit (t, tbl, op, instance, generation, allocated_at)
  VALUES (CAST(ROUND((julianday('now') - 2440587.5) * 86400000.0) AS INTEGER), 'hold', 'd',
          OLD.instance, OLD.generation, OLD.allocated_at);
END;

-- The applied index moves last in each entry's transaction: it closes the group of that commit.
CREATE TRIGGER cor210_applied_i AFTER INSERT ON applied BEGIN
  INSERT INTO cor210_audit (t, tbl, op, num)
  VALUES (CAST(ROUND((julianday('now') - 2440587.5) * 86400000.0) AS INTEGER), 'commit', 'i', NEW.log_idx);
END;
CREATE TRIGGER cor210_applied_u AFTER UPDATE ON applied BEGIN
  INSERT INTO cor210_audit (t, tbl, op, num)
  VALUES (CAST(ROUND((julianday('now') - 2440587.5) * 86400000.0) AS INTEGER), 'commit', 'u', NEW.log_idx);
END;
COMMIT;
