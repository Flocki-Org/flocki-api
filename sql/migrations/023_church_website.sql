CREATE TABLE IF NOT EXISTS website_publications (
    id SERIAL PRIMARY KEY, created TIMESTAMP NOT NULL, content JSON NOT NULL
);
CREATE TABLE IF NOT EXISTS church_website (
    id INTEGER PRIMARY KEY, revision INTEGER NOT NULL, draft JSON NOT NULL,
    live INTEGER REFERENCES website_publications(id)
);
CREATE TABLE IF NOT EXISTS website_images (
    id INTEGER PRIMARY KEY REFERENCES media_items(id), name VARCHAR(150) NOT NULL
);
