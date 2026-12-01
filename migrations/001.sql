CREATE TABLE IF NOT EXISTS scheduler (id INT PRIMARY KEY) ENGINE=InnoDB;
INSERT IGNORE INTO scheduler(id) VALUES(1);
CREATE TABLE IF NOT EXISTS tasks (
 id CHAR(32) PRIMARY KEY, owner VARCHAR(80) NOT NULL,
 session VARCHAR(80) NOT NULL, kind VARCHAR(16) NOT NULL,
 payload MEDIUMTEXT NOT NULL,
 status VARCHAR(24) NOT NULL, phase VARCHAR(24) NOT NULL,
 created DOUBLE NOT NULL, updated DOUBLE NOT NULL, started DOUBLE, lease DOUBLE,
 worker VARCHAR(80), cancel BOOLEAN NOT NULL DEFAULT FALSE, report_id CHAR(32), version INT,
 clarification VARCHAR(16), budget_usage TEXT NULL,
 KEY task_dispatch(status,created), KEY task_session(owner,session)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
CREATE TABLE IF NOT EXISTS request_keys (
 owner VARCHAR(80) NOT NULL, idem VARCHAR(80) NOT NULL, request_hash CHAR(64) NOT NULL,
 task_id CHAR(32) NOT NULL, PRIMARY KEY(owner,idem)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
CREATE TABLE IF NOT EXISTS events (
 seq BIGINT PRIMARY KEY AUTO_INCREMENT, task_id CHAR(32) NOT NULL, body TEXT NOT NULL,
 KEY events_task(task_id,seq)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE TABLE IF NOT EXISTS report_categories (
 owner VARCHAR(80) NOT NULL, id CHAR(32) NOT NULL, name VARCHAR(80) NOT NULL,
 PRIMARY KEY(owner,id), UNIQUE KEY report_category_name(owner,name), UNIQUE KEY report_category_id(id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
CREATE TABLE IF NOT EXISTS versions (
 report_id CHAR(32) COLLATE utf8mb4_bin NOT NULL, version INT NOT NULL, definition MEDIUMTEXT NOT NULL,
 PRIMARY KEY(report_id,version)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE TABLE IF NOT EXISTS reports (
 id CHAR(32) PRIMARY KEY, owner VARCHAR(80) NOT NULL,
 active_version INT NOT NULL, updated DOUBLE NOT NULL,
 category_id CHAR(32) NOT NULL, name VARCHAR(80) NULL, description VARCHAR(200) NOT NULL DEFAULT '',
 published_version INT NULL,
 CONSTRAINT reports_shared_category_fk FOREIGN KEY(category_id) REFERENCES report_categories(id),
 CONSTRAINT reports_active_version_fk FOREIGN KEY(id,active_version) REFERENCES versions(report_id,version),
 CONSTRAINT reports_published_version_fk FOREIGN KEY(id,published_version) REFERENCES versions(report_id,version)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
CREATE TABLE IF NOT EXISTS datasets (
 id CHAR(32) PRIMARY KEY, task_id CHAR(32) NOT NULL, definition MEDIUMTEXT NOT NULL,
 KEY datasets_task(task_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE TABLE IF NOT EXISTS report_model_limit_cases (
 task_id CHAR(32) PRIMARY KEY, kind VARCHAR(16) NOT NULL,
 report_id CHAR(32), base_version INT,
 instruction TEXT, answers TEXT NOT NULL,
 last_phase VARCHAR(24) NOT NULL, model_name TEXT NOT NULL,
 budget_scope VARCHAR(80), model_call_limit INT, budget_usage TEXT NOT NULL,
 failed_at DOUBLE NOT NULL, KEY report_model_limit_time(failed_at)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
