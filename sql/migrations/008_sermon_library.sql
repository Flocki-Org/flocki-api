ALTER TABLE service_plan_items ADD COLUMN IF NOT EXISTS sermon_id INTEGER REFERENCES sermons(id) ON DELETE SET NULL;
CREATE UNIQUE INDEX IF NOT EXISTS ux_service_plan_items_sermon ON service_plan_items (sermon_id);
INSERT INTO sermons (title, passage, preacher_id, preacher_name, service_notes, legacy_plan_item_id)
SELECT title, scripture_reference, person_id, person_name, notes, id
FROM service_plan_items
WHERE occurrence_id IS NOT NULL AND item_type = 'sermon' AND sermon_id IS NULL
  AND (nullif(btrim(title), '') IS NOT NULL OR nullif(btrim(scripture_reference), '') IS NOT NULL
       OR person_id IS NOT NULL OR nullif(btrim(person_name), '') IS NOT NULL OR nullif(btrim(notes), '') IS NOT NULL)
ON CONFLICT (legacy_plan_item_id) DO NOTHING;
UPDATE service_plan_items AS item SET sermon_id = sermon.id
FROM sermons AS sermon WHERE item.id = sermon.legacy_plan_item_id AND item.sermon_id IS NULL;
