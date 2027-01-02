-- Schema, version 1 (SQLite). Times are UTC ISO-8601 text set by the server.
PRAGMA foreign_keys = ON;

-- Master data ---------------------------------------------------------------
CREATE TABLE product (product_id TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE machine (
  machine_id TEXT PRIMARY KEY,
  status TEXT NOT NULL DEFAULT 'UP' CHECK (status IN ('UP', 'DOWN'))
);
CREATE TABLE defect_code (code TEXT PRIMARY KEY, name TEXT NOT NULL);
CREATE TABLE material_lot (
  material_lot_id TEXT PRIMARY KEY, material TEXT NOT NULL,
  property_value REAL                     -- incoming inspection result
);

-- A released route never changes; a change is a new version. Lots keep the version they started on.
CREATE TABLE route (
  route_id INTEGER PRIMARY KEY, product_id TEXT NOT NULL REFERENCES product,
  version INTEGER NOT NULL, released_at TEXT NOT NULL, UNIQUE (product_id, version)
);
CREATE TABLE route_step (
  route_id INTEGER NOT NULL REFERENCES route, seq INTEGER NOT NULL CHECK (seq > 0),
  operation TEXT NOT NULL, PRIMARY KEY (route_id, seq), UNIQUE (route_id, operation)
);
CREATE TABLE operation_machine (          -- which machines may run an operation
  operation TEXT NOT NULL, machine_id TEXT NOT NULL REFERENCES machine,
  PRIMARY KEY (operation, machine_id)
);
CREATE TABLE collection_item (            -- what must be recorded at track-out
  route_id INTEGER NOT NULL, seq INTEGER NOT NULL, name TEXT NOT NULL,
  kind TEXT NOT NULL CHECK (kind IN ('METRIC', 'PARAM')),
  required INTEGER NOT NULL DEFAULT 1 CHECK (required IN (0, 1)),
  spec_low REAL, spec_high REAL,          -- engineering limits, not control limits
  PRIMARY KEY (route_id, seq, name),
  FOREIGN KEY (route_id, seq) REFERENCES route_step (route_id, seq)
);
CREATE TRIGGER route_step_no_update BEFORE UPDATE ON route_step
  BEGIN SELECT RAISE(ABORT, 'released routes never change'); END;
CREATE TRIGGER collection_item_no_update BEFORE UPDATE ON collection_item
  BEGIN SELECT RAISE(ABORT, 'released routes never change'); END;

-- Execution -----------------------------------------------------------------
CREATE TABLE work_order (
  work_order_id TEXT PRIMARY KEY, route_id INTEGER NOT NULL REFERENCES route,
  qty INTEGER NOT NULL CHECK (qty > 0), created_at TEXT NOT NULL
);
CREATE TABLE lot (
  lot_id TEXT PRIMARY KEY, work_order_id TEXT NOT NULL REFERENCES work_order,
  route_id INTEGER NOT NULL, seq INTEGER NOT NULL,   -- current step
  status TEXT NOT NULL DEFAULT 'QUEUED'
    CHECK (status IN ('QUEUED', 'RUNNING', 'COMPLETED', 'SCRAPPED')),
  start_qty INTEGER NOT NULL CHECK (start_qty > 0),
  qty INTEGER NOT NULL CHECK (qty BETWEEN 0 AND start_qty),   -- good units left
  FOREIGN KEY (route_id, seq) REFERENCES route_step (route_id, seq)
);
CREATE TABLE lot_step (                   -- one pass of one lot through one step
  lot_step_id INTEGER PRIMARY KEY, lot_id TEXT NOT NULL REFERENCES lot,
  seq INTEGER NOT NULL, operation TEXT NOT NULL,
  pass_no INTEGER NOT NULL CHECK (pass_no > 0),      -- above 1 means rework
  machine_id TEXT NOT NULL REFERENCES machine,
  started_at TEXT NOT NULL, ended_at TEXT,
  qty_in INTEGER NOT NULL, qty_out INTEGER CHECK (qty_out BETWEEN 0 AND qty_in),
  UNIQUE (lot_id, seq, pass_no),
  CHECK ((ended_at IS NULL) = (qty_out IS NULL))
);
CREATE UNIQUE INDEX one_open_step_per_lot ON lot_step (lot_id) WHERE ended_at IS NULL;
CREATE UNIQUE INDEX one_open_lot_per_machine ON lot_step (machine_id) WHERE ended_at IS NULL;

CREATE TABLE step_value (
  lot_step_id INTEGER NOT NULL REFERENCES lot_step, name TEXT NOT NULL, value REAL NOT NULL,
  PRIMARY KEY (lot_step_id, name)
);
CREATE TABLE step_defect (
  lot_step_id INTEGER NOT NULL REFERENCES lot_step, code TEXT NOT NULL REFERENCES defect_code,
  units INTEGER NOT NULL CHECK (units > 0), PRIMARY KEY (lot_step_id, code)
);
CREATE TABLE step_material (              -- genealogy, searchable both ways
  lot_step_id INTEGER NOT NULL REFERENCES lot_step,
  material_lot_id TEXT NOT NULL REFERENCES material_lot,
  PRIMARY KEY (lot_step_id, material_lot_id)
);
CREATE INDEX step_material_by_material ON step_material (material_lot_id);

-- A lot is on hold while it has any hold with released_at IS NULL.
CREATE TABLE hold (
  hold_id INTEGER PRIMARY KEY, lot_id TEXT NOT NULL REFERENCES lot,
  source TEXT NOT NULL,                   -- 'operator', 'spec', 'lotwatch' or 'equipment'
  source_ref TEXT,                        -- e.g. line and alert id; makes automatic holds repeatable
  reason TEXT NOT NULL, placed_by TEXT NOT NULL, placed_at TEXT NOT NULL,
  released_by TEXT, released_at TEXT, disposition TEXT
    CHECK (disposition IN ('CONTINUE', 'REWORK', 'SCRAP')),
  release_note TEXT,
  UNIQUE (source, source_ref, lot_id),
  CHECK ((released_at IS NULL) = (released_by IS NULL)
     AND (released_at IS NULL) = (disposition IS NULL)
     AND (released_at IS NULL) = (release_note IS NULL))
);
CREATE INDEX open_holds ON hold (lot_id) WHERE released_at IS NULL;

-- History -------------------------------------------------------------------
CREATE TABLE event (
  event_id INTEGER PRIMARY KEY, at TEXT NOT NULL, actor TEXT NOT NULL,
  type TEXT NOT NULL, lot_id TEXT REFERENCES lot, payload TEXT NOT NULL DEFAULT '{}',
  request_id TEXT UNIQUE                  -- a retried request is applied once
);
CREATE INDEX event_by_lot ON event (lot_id, event_id);
CREATE INDEX event_machine_status ON event (event_id) WHERE type = 'SET_MACHINE_STATUS';
CREATE TRIGGER event_no_update BEFORE UPDATE ON event
  BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
CREATE TRIGGER event_no_delete BEFORE DELETE ON event
  BEGIN SELECT RAISE(ABORT, 'events are append-only'); END;
