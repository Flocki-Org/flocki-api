-- A blank library on both fresh and existing installations.
CREATE TABLE IF NOT EXISTS named_service_templates (
    id SERIAL PRIMARY KEY,
    name VARCHAR(120) NOT NULL,
    name_key VARCHAR(360) UNIQUE NOT NULL,
    items JSON NOT NULL
);
