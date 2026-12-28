-- 旅游规划智能体 · 离线样本库 Schema（SQLite）
-- 设计要点：所有外部数据表均带来源与核验字段，供报告追溯与界面展示

PRAGMA foreign_keys = ON;

-- 城市
CREATE TABLE IF NOT EXISTS city (
    city_id      TEXT PRIMARY KEY,          -- 如 xian / chengdu
    name         TEXT NOT NULL,             -- 西安
    province     TEXT,
    lat          REAL,
    lng          REAL,
    source_url   TEXT,
    fetched_at   TEXT,                      -- ISO8601
    verified     INTEGER DEFAULT 0          -- 0 未核实 / 1 已核实
);

-- POI（景点 / 餐饮 / 交通枢纽）
CREATE TABLE IF NOT EXISTS poi (
    poi_id       TEXT PRIMARY KEY,
    city_id      TEXT NOT NULL,
    name         TEXT NOT NULL,
    category     TEXT,                      -- 景点 / 餐饮 / 交通枢纽 / 商圈
    tags         TEXT,                      -- 逗号分隔：亲子,摄影,美食,室内,低强度
    address      TEXT,
    lat          REAL,
    lng          REAL,
    open_time    TEXT,                      -- 08:30
    close_time   TEXT,                      -- 17:30
    closed_days  TEXT,                      -- 周一 / 法定节假日 等
    duration_min INTEGER,                   -- 建议游玩时长（分钟）
    intensity    INTEGER,                   -- 1-5 体力强度
    price        REAL,                      -- 门票（元），NULL 表示未核实
    price_note   TEXT,                      -- 免费 / 学生票半价 等
    need_reserve INTEGER DEFAULT 0,         -- 是否需预约
    source_url   TEXT NOT NULL,             -- 必须可点开
    fetched_at   TEXT NOT NULL,
    verified     INTEGER DEFAULT 0,
    FOREIGN KEY (city_id) REFERENCES city(city_id)
);

-- 票务与开放时间补充（同一 POI 可能有季节性价格 / 淡旺季）
CREATE TABLE IF NOT EXISTS ticket (
    ticket_id    TEXT PRIMARY KEY,
    poi_id       TEXT NOT NULL,
    season       TEXT,                      -- 旺季 / 淡季 / 全年
    price        REAL,
    open_time    TEXT,
    close_time   TEXT,
    closed_days  TEXT,
    source_url   TEXT NOT NULL,
    fetched_at   TEXT NOT NULL,
    verified     INTEGER DEFAULT 0,
    FOREIGN KEY (poi_id) REFERENCES poi(poi_id)
);

-- 采集与核验日志（对应"数据可核查"要求）
CREATE TABLE IF NOT EXISTS fetch_log (
    log_id       TEXT PRIMARY KEY,
    target       TEXT,                      -- poi / ticket / weather
    target_id    TEXT,
    source_url   TEXT,
    fetched_at   TEXT,
    http_status  INTEGER,
    result       TEXT,                      -- ok / not_found / unverified / error
    note         TEXT
);

-- 历史行程与用户反馈（记忆层）
CREATE TABLE IF NOT EXISTS itinerary_log (
    itinerary_id TEXT PRIMARY KEY,
    user_key     TEXT,                      -- 本地会话标识，不含真实身份
    city_id      TEXT,
    prefs_json   TEXT,
    plan_json    TEXT,
    created_at   TEXT,
    feedback     TEXT,                      -- 采纳 / 否决原因
    replanned    INTEGER DEFAULT 0          -- 是否经过重规划
);

CREATE INDEX IF NOT EXISTS idx_poi_city  ON poi(city_id);
CREATE INDEX IF NOT EXISTS idx_poi_tags  ON poi(tags);
CREATE INDEX IF NOT EXISTS idx_ticket_poi ON ticket(poi_id);
