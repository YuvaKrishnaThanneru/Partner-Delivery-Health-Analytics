CREATE SCHEMA IF NOT EXISTS {{ schema }};

CREATE TABLE IF NOT EXISTS {{ schema }}.partners (
    partner_id          VARCHAR(16)  NOT NULL,
    partner_type        VARCHAR(32)  NOT NULL,
    manual_xml          BOOLEAN,
    quality_multiplier  DOUBLE PRECISION,
    titles_per_year     INTEGER
);

CREATE TABLE IF NOT EXISTS {{ schema }}.deliveries (
    delivery_id         VARCHAR(16)  NOT NULL,
    partner_id          VARCHAR(16)  NOT NULL,
    work_type           VARCHAR(16),
    territory           VARCHAR(4),
    offer_type          VARCHAR(8),
    alt_audio_locales   INTEGER,
    subtitle_locales    INTEGER,
    launch_date         DATE         NOT NULL,
    qc_load_factor      DOUBLE PRECISION
);

CREATE TABLE IF NOT EXISTS {{ schema }}.events (
    event_id            BIGINT       NOT NULL,
    delivery_id         VARCHAR(16)  NOT NULL,
    partner_id          VARCHAR(16)  NOT NULL,
    component           VARCHAR(16)  NOT NULL,
    component_id        VARCHAR(32)  NOT NULL,
    attempt             INTEGER      NOT NULL,
    event_type          VARCHAR(32)  NOT NULL,
    event_ts            TIMESTAMP    NOT NULL,
    code                VARCHAR(32),
    severity            VARCHAR(16)
){% if engine == 'redshift' %} DISTKEY (delivery_id) COMPOUND SORTKEY (delivery_id, component_id, event_ts){% endif %};

CREATE TABLE IF NOT EXISTS {{ schema }}.defect_catalog (
    code        VARCHAR(32)  NOT NULL,
    category    VARCHAR(32),
    component   VARCHAR(16),
    name        VARCHAR(128),
    severity    VARCHAR(16)
);

CREATE TABLE IF NOT EXISTS {{ schema }}.packaging_checks (
    code        VARCHAR(32)  NOT NULL,
    component   VARCHAR(16),
    name        VARCHAR(128),
    source_note VARCHAR(128)
);

-- Written by the launch-risk model (src/delivery/risk_model.py).
CREATE TABLE IF NOT EXISTS {{ schema }}.launch_risk_scores (
    delivery_id   VARCHAR(16) NOT NULL,
    scored_at     DATE        NOT NULL,
    risk_score    DOUBLE PRECISION,
    risk_band     VARCHAR(8),
    top_driver    VARCHAR(128)
);
