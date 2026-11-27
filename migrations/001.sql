CREATE TABLE IF NOT EXISTS scheduler (id INT PRIMARY KEY) ENGINE=InnoDB;
INSERT IGNORE INTO scheduler(id) VALUES(1);
CREATE TABLE IF NOT EXISTS tasks (
 id CHAR(32) PRIMARY KEY, owner VARCHAR(80) NOT NULL,
 scope CHAR(64) NOT NULL, session VARCHAR(80) NOT NULL, kind VARCHAR(16) NOT NULL,
 payload MEDIUMTEXT NOT NULL,
 status VARCHAR(24) NOT NULL, phase VARCHAR(24) NOT NULL,
 created DOUBLE NOT NULL, updated DOUBLE NOT NULL, started DOUBLE, lease DOUBLE,
 worker VARCHAR(80), cancel BOOLEAN NOT NULL DEFAULT FALSE, report_id CHAR(32), version INT,
 clarification VARCHAR(16), budget_usage TEXT NULL,
 KEY task_dispatch(status,created), KEY task_session(owner,session)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
CREATE TABLE IF NOT EXISTS request_keys (
 owner VARCHAR(80) NOT NULL, idem VARCHAR(80) NOT NULL, request_hash CHAR(64) NOT NULL,
 scope CHAR(64) NOT NULL, task_id CHAR(32) NOT NULL, PRIMARY KEY(owner,idem)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
CREATE TABLE IF NOT EXISTS events (
 seq BIGINT PRIMARY KEY AUTO_INCREMENT, task_id CHAR(32) NOT NULL, body TEXT NOT NULL,
 KEY events_task(task_id,seq)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE TABLE IF NOT EXISTS report_categories (
 owner VARCHAR(80) NOT NULL, id CHAR(32) NOT NULL, name VARCHAR(80) NOT NULL,
 PRIMARY KEY(owner,id), UNIQUE KEY report_category_name(owner,name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
CREATE TABLE IF NOT EXISTS versions (
 report_id CHAR(32) COLLATE utf8mb4_bin NOT NULL, version INT NOT NULL, definition MEDIUMTEXT NOT NULL,
 PRIMARY KEY(report_id,version)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE TABLE IF NOT EXISTS reports (
 id CHAR(32) PRIMARY KEY, owner VARCHAR(80) NOT NULL,
 scope CHAR(64) NOT NULL, active_version INT NOT NULL, updated DOUBLE NOT NULL,
 category_id CHAR(32) NOT NULL, name VARCHAR(80) NULL, description VARCHAR(200) NOT NULL DEFAULT '',
 published_version INT NULL,
 CONSTRAINT reports_category_fk FOREIGN KEY(owner,category_id) REFERENCES report_categories(owner,id),
 CONSTRAINT reports_active_version_fk FOREIGN KEY(id,active_version) REFERENCES versions(report_id,version),
 CONSTRAINT reports_published_version_fk FOREIGN KEY(id,published_version) REFERENCES versions(report_id,version)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
CREATE TABLE IF NOT EXISTS datasets (
 id CHAR(32) PRIMARY KEY, task_id CHAR(32) NOT NULL, definition MEDIUMTEXT NOT NULL,
 KEY datasets_task(task_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
CREATE TABLE IF NOT EXISTS rate_limits (
 bucket CHAR(64) PRIMARY KEY, count INT NOT NULL, expires DOUBLE NOT NULL
) ENGINE=InnoDB;
CREATE TABLE IF NOT EXISTS streams (
 id CHAR(32) PRIMARY KEY, owner VARCHAR(80) NOT NULL, expires DOUBLE NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin;
