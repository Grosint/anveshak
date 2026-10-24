-- =============================================================================
-- ANVESHAK - Youth Grievance capability seed (SYNTHETIC DEMO DATA)
-- =============================================================================
-- Purpose: the Youth Grievance topic already has real collected content,
-- clusters, signals and a generated report. Eight capability tables are empty,
-- so those capabilities are invisible in a walkthrough. This script fills them.
--
-- Every row inserted here is SYNTHETIC. Each carries "synthetic": true in its
-- labels JSONB so it can be told apart from collected data and removed later:
--   DELETE FROM <table> WHERE labels->>'synthetic' = 'true';
--
-- Properties:
--   - ADDITIVE. Never truncates. Collected data is untouched; the only
--     DELETE is of this seed's own synthetic cap-ent- rows, rebuilt in section 3.
--   - Idempotent. Fixed 'cap-' prefixed ids plus ON CONFLICT DO NOTHING.
--
-- Usage:
--   docker exec -i anveshak-postgres-1 psql -U anveshak -d anveshak \
--     < scripts/seed_youth_grievance_capabilities.sql
-- =============================================================================

BEGIN;

-- Topic, org and actors this seed is scoped to.
\set topic     '6917b8b2-9202-45ec-af1c-5d24b543095b'
\set org       'org-anshul'
\set analyst   'a0000000-0000-0000-0000-000000000001'
\set admin     'a0000000-0000-0000-0000-000000000002'
\set report    '71719b15-262e-43d8-b007-b18dab0a9267'
\set cl_mobil  'aca139d6-2fd4-5b01-978d-e5eeb8f8d71e'
\set cl_policy '3f6c4900-d1c5-5eba-837b-9c7f20a8f1a4'
\set cl_lko    'f4dbc1d3-d370-5b1b-a8be-0f9a74545f36'

-- =============================================================================
-- 1. MEDIA ASSETS AND VISION RESULTS
-- Capability: images and video pulled from scraped posts are analysed in the
-- isolated vision service. Deepfake output is a probability, never a boolean
-- (architectural rule 7), so the analyst owns the threshold decision.
-- =============================================================================

INSERT INTO media_assets (id, content_item_id, asset_type, storage_path, content_hash, exif_data, phash, created_at, labels) VALUES
-- Crowd photo attached to the Patna mahapanchayat claim. EXIF intact and
-- consistent with the stated place, which corroborates the post.
('cap-media-0001', 'eb6e6057-f793-434f-899d-561934376896', 'image',
 '/data/media/2026/07/cap-media-0001.jpg',
 'a1f4c9e2b7d83f6015ae4c2d9b8e7f301c5a6d4b2e9f8a7c3b1d5e6f4a8c9b2d',
 '{"Make": "Xiaomi", "Model": "Redmi Note 12", "DateTimeOriginal": "2026:07:17 11:42:08", "GPSLatitude": 25.5941, "GPSLongitude": 85.1376, "Software": null, "ImageWidth": 4080, "ImageHeight": 3060}'::jsonb,
 -7213498561023847, '2026-07-17 12:05:00+00',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb),

-- Video of a claimed leader address. EXIF fully stripped and re-encoded, which
-- on its own proves nothing but raises the priority of the vision check.
('cap-media-0002', 'ea522dc5-2e50-4d1d-88b4-93e577a81cfc', 'video',
 '/data/media/2026/07/cap-media-0002.mp4',
 'c7e2b8a4d6f9103e5a7c2b4d8e6f901a3c5b7d9e2f4a6c8b1d3e5f7a9c2b4d6e',
 '{"Make": null, "Model": null, "DateTimeOriginal": null, "Software": "Lavf59.27.100", "note": "container metadata only, all capture EXIF absent"}'::jsonb,
 4820193756201483, '2026-07-19 08:30:00+00',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb),

-- Recruitment-calendar document image circulated as an official order.
('cap-media-0003', 'c0e539dc-db63-41bd-bc03-b3f4062b481a', 'image',
 '/data/media/2026/07/cap-media-0003.jpg',
 'f3a7c1e9b5d24086c2a4e6b8d1f3059a7c9e2b4d6f8a1c3e5b7d9f2a4c6e8b1d',
 '{"Make": null, "Model": null, "Software": "Adobe Photoshop 25.0 (Windows)", "DateTimeOriginal": "2026:07:16 22:14:51", "ModifyDate": "2026:07:17 01:09:33"}'::jsonb,
 -1592038475610293, '2026-07-17 06:15:00+00',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb),

-- Bus-mobilisation photo. Near-identical to an image already in the corpus,
-- which the perceptual hash catches even though the file bytes differ.
('cap-media-0004', '808555de-b94c-4c61-8159-c84c302bf21a', 'image',
 '/data/media/2026/07/cap-media-0004.jpg',
 'b9d3f5a7c1e28046b2d4f6a8c1e3059b7d9f2a4c6e8b1d3f5a7c9e2b4d6f8a1c',
 '{"Make": "samsung", "Model": "SM-A546E", "DateTimeOriginal": "2026:07:18 05:58:12", "GPSLatitude": 26.8467, "GPSLongitude": 80.9462, "ImageWidth": 4000, "ImageHeight": 2252}'::jsonb,
 -7213498561023801, '2026-07-18 06:40:00+00',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb)
ON CONFLICT (id) DO NOTHING;

INSERT INTO vision_results (id, media_asset_id, yolo_detections, clip_labels, deepfake_score, deepfake_model, synthetic_probability, processed_at, labels) VALUES
-- Authentic crowd photo. Low manipulation probability. Object counts give the
-- analyst an independent read on turnout against the claimed figure.
('cap-vision-0001', 'cap-media-0001',
 '[{"class": "person", "confidence": 0.94, "count": 118}, {"class": "bus", "confidence": 0.88, "count": 3}, {"class": "banner", "confidence": 0.71, "count": 6}, {"class": "motorcycle", "confidence": 0.82, "count": 11}]'::jsonb,
 '[{"label": "outdoor political rally", "score": 0.91}, {"label": "daytime street gathering", "score": 0.84}, {"label": "protest march", "score": 0.77}]'::jsonb,
 0.07, 'prithivida/deepfake-detector-onnx', 0.11, '2026-07-17 12:11:24+00',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb),

-- Video of the claimed address. High manipulation probability. Presented as a
-- probability so the analyst decides, and never as an is_deepfake boolean.
('cap-vision-0002', 'cap-media-0002',
 '[{"class": "person", "confidence": 0.97, "count": 1}, {"class": "microphone", "confidence": 0.79, "count": 1}]'::jsonb,
 '[{"label": "single speaker to camera", "score": 0.93}, {"label": "indoor press statement", "score": 0.68}]'::jsonb,
 0.83, 'prithivida/deepfake-detector-onnx', 0.88, '2026-07-19 08:44:07+00',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb),

-- Document image. Mid-range score, the hardest and most honest case: editor
-- software in EXIF plus an inconclusive model output means human review.
('cap-vision-0003', 'cap-media-0003',
 '[{"class": "document", "confidence": 0.90, "count": 1}]'::jsonb,
 '[{"label": "official notice or circular", "score": 0.86}, {"label": "printed government letterhead", "score": 0.62}]'::jsonb,
 0.48, 'prithivida/deepfake-detector-onnx', 0.55, '2026-07-17 06:22:41+00',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb),

-- Bus photo. Deepfake score is null: the model did not load for this asset.
-- Null, never 0.0, so the call site cannot mistake a failure for a clean pass.
('cap-vision-0004', 'cap-media-0004',
 '[{"class": "bus", "confidence": 0.93, "count": 7}, {"class": "person", "confidence": 0.89, "count": 46}]'::jsonb,
 '[{"label": "coach buses parked in a row", "score": 0.90}, {"label": "boarding passengers", "score": 0.81}]'::jsonb,
 NULL, 'prithivida/deepfake-detector-onnx', NULL, '2026-07-18 06:51:19+00',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true, "vision_error": "deepfake model not loaded, score withheld"}'::jsonb)
ON CONFLICT (id) DO NOTHING;

-- =============================================================================
-- 2. CREDIBILITY AUDIT LOG
-- Capability: architectural rule 8. Every credibility_score change writes an
-- audit row. There are no silent updates, so a score is always defensible.
-- Both directions appear: boosts and drops, automatic and analyst-initiated.
-- =============================================================================

INSERT INTO credibility_audit_log (id, source_id, org_id, old_score, new_score, reason, changed_by, created_at, labels)
SELECT v.id, v.source_id, :'org', v.old_score, v.new_score, v.reason, v.changed_by, v.created_at,
       '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb
FROM (VALUES
  ('cap-cred-0001', '1708b121-302a-444f-b215-bc6d5e1d03ec', 76.0, 80.0,
   'corroboration: 4 of 5 sampled items independently confirmed by 2 or more other sources', 'system:credibility_engine',
   '2026-06-11 03:10:00+00'::timestamptz),
  ('cap-cred-0002', '4cd7dfba-2349-4fec-8dd9-1e89fbaf487c', 58.0, 50.0,
   'contradiction: turnout figure contradicted by 3 higher-credibility sources', 'system:credibility_engine',
   '2026-07-02 04:22:00+00'::timestamptz),
  ('cap-cred-0003', '4cd7dfba-2349-4fec-8dd9-1e89fbaf487c', 50.0, 42.0,
   'manipulated media: asset cap-media-0002 returned deepfake probability 0.83', 'system:credibility_engine',
   '2026-07-19 08:45:00+00'::timestamptz),
  ('cap-cred-0004', '38dfe81e-fa88-49fa-818c-325d43f78396', 80.0, 80.0,
   'periodic review, no change: sampled items consistent with prior assessment', 'system:credibility_engine',
   '2026-08-01 03:05:00+00'::timestamptz),
  ('cap-cred-0005', '52ca9e3c-71dc-4e21-bf81-d436a6409a14', 50.0, 64.0,
   'analyst override: outlet verified as registered publication, editorial masthead confirmed', 'a0000000-0000-0000-0000-000000000001',
   '2026-08-14 09:30:00+00'::timestamptz),
  ('cap-cred-0006', '19ade1da-4897-4c55-9027-acc998721f12', 66.0, 58.0,
   'paywall stub: 6 of 10 fetched items returned truncated body below quality floor', 'system:credibility_engine',
   '2026-09-04 03:18:00+00'::timestamptz)
) AS v(id, source_id, old_score, new_score, reason, changed_by, created_at)
ON CONFLICT (id) DO NOTHING;

-- =============================================================================
-- 3. IDENTIFIER CLUSTERS (ENGINE C)
-- Capability: identifiers are pulled out of unstructured text and clustered by
-- value, so one phone number or handle links otherwise unrelated posts across
-- platforms. source_count is what matters: it counts distinct sources, so a
-- number repeated by one account does not look like corroboration.
--
-- source_count and content_item_count are inserted as 0 and derived from the
-- membership rows below, never written by hand. identifier_convergence fires
-- on source_count and prints the source list beside it, so a hand-written
-- count that disagreed with the membership produced a signal reading
-- "across 3 independent sources" above a list of 2.
--
-- Types and values are spelled exactly as identifiers.py writes them: UPI, not
-- UPI_ID; PHONE_IN '9876543210', not PHONE '+919876543210'; a Telegram handle
-- without its '@'. Every consumer, Situation Binding and Engine C included,
-- matches on that spelling, and a seed that used its own matched nothing
-- (issue #67). tests/unit/test_seed_identifier_vocabulary.py enforces it.
--
-- The memberships deliberately put the same UPI ID, Telegram handle and
-- domain on items in more than one Narrative Cluster. None of these values
-- occurs in any collected item's text: the overlap is planted, and is what
-- Situation Binding then detects, binding the three clusters into one
-- Situation. The binder is never told the answer; only its evidence is
-- synthetic, and every planted row says so in its labels.
-- =============================================================================

INSERT INTO identifier_clusters (id, topic_id, identifier_type, identifier_value, source_count, content_item_count, first_seen_at, last_seen_at, labels) VALUES
-- Coordination number appearing across Telegram and an open web listing.
('cap-ident-0001', '6917b8b2-9202-45ec-af1c-5d24b543095b', 'PHONE_IN', '9876543210', 0, 0,
 '2026-06-28 07:14:00+00', '2026-07-18 19:02:00+00',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb),
('cap-ident-0002', '6917b8b2-9202-45ec-af1c-5d24b543095b', 'PHONE_IN', '8800112233', 0, 0,
 '2026-07-05 11:40:00+00', '2026-07-09 16:20:00+00',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb),
-- Collection UPI handle, the money question a commissioner asks first.
('cap-ident-0003', '6917b8b2-9202-45ec-af1c-5d24b543095b', 'UPI', 'cjpfund@okaxis', 0, 0,
 '2026-06-19 05:55:00+00', '2026-07-20 21:11:00+00',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb),
('cap-ident-0004', '6917b8b2-9202-45ec-af1c-5d24b543095b', 'UPI', 'yuvamorcha.donate@ybl', 0, 0,
 '2026-07-01 08:05:00+00', '2026-07-17 13:44:00+00',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb),
-- Telegram handles: the channel that took over after the main account went down.
('cap-ident-0005', '6917b8b2-9202-45ec-af1c-5d24b543095b', 'TELEGRAM_HANDLE', 'cjp_official_updates', 0, 0,
 '2026-06-05 04:30:00+00', '2026-07-20 22:50:00+00',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb),
('cap-ident-0006', '6917b8b2-9202-45ec-af1c-5d24b543095b', 'TELEGRAM_HANDLE', 'cjp_backup_channel', 0, 0,
 '2026-07-08 17:25:00+00', '2026-07-21 06:12:00+00',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb),
-- Crypto wallet solicited alongside the UPI handle in the same posts.
('cap-ident-0007', '6917b8b2-9202-45ec-af1c-5d24b543095b', 'CRYPTO_TRC20', 'TQ5NMqJp8kR3vWxYzL7cGdHf2BnAe9Sut4', 0, 0,
 '2026-07-11 12:00:00+00', '2026-07-16 18:35:00+00',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb),
-- Domain hosting the recruitment-calendar PDF the edited image claims to quote.
('cap-ident-0008', '6917b8b2-9202-45ec-af1c-5d24b543095b', 'URL_DOMAIN', 'bharti-calendar-2026.in', 0, 0,
 '2026-07-14 09:10:00+00', '2026-07-19 20:05:00+00',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb)
-- DO UPDATE on the spelling only, so a database seeded by an earlier version
-- of this file (UPI_ID, PHONE, '@' handles) converges on a re-run.
ON CONFLICT (id) DO UPDATE SET
    identifier_type = EXCLUDED.identifier_type,
    identifier_value = EXCLUDED.identifier_value,
    updated_at = NOW()
WHERE (identifier_clusters.identifier_type, identifier_clusters.identifier_value)
   IS DISTINCT FROM (EXCLUDED.identifier_type, EXCLUDED.identifier_value);

-- Link each identifier cluster to the content items it was found in. source_id
-- is read from content_items so every membership row points at the real source.
INSERT INTO identifier_cluster_items (identifier_cluster_id, content_item_id, source_id)
SELECT m.cluster_id, c.id, c.source_id
FROM (VALUES
  ('cap-ident-0001', 'a95d2912-5f80-4d5f-915b-6196dfe435f0'),
  ('cap-ident-0001', '87ad0fec-d08a-48e2-b524-fc44adf20ad1'),
  ('cap-ident-0001', 'eb6e6057-f793-434f-899d-561934376896'),
  ('cap-ident-0001', 'ba5125e2-5114-4923-a3c0-0809dabb6e29'),
  ('cap-ident-0001', '48d44937-769e-4b5b-891e-99293f6096ca'),
  ('cap-ident-0002', '7c6d778b-c658-495a-a13d-560b871f7638'),
  ('cap-ident-0002', '808555de-b94c-4c61-8159-c84c302bf21a'),
  ('cap-ident-0003', '8c72ad44-4505-4b36-9333-6737204a25ba'),
  ('cap-ident-0003', '91516722-b361-4f74-97a9-c4e6d06dc604'),
  ('cap-ident-0003', 'a95d2912-5f80-4d5f-915b-6196dfe435f0'),
  ('cap-ident-0003', '53398923-ce7d-48f5-b1fb-bac7ef8a1b34'),
  ('cap-ident-0003', '2c188ccf-5b2b-4986-a457-6b3d899ba78a'),
  ('cap-ident-0003', 'bc66c86c-2464-46d0-bf01-b67673f52079'),
  ('cap-ident-0003', '600659c6-9437-4829-846e-b58a4fd65440'),
  ('cap-ident-0004', '2bcbda2b-78e0-4d37-8201-9d4d68245ceb'),
  ('cap-ident-0004', 'd42b3a38-55d4-4e6f-8936-79b65c55356e'),
  ('cap-ident-0005', 'ea522dc5-2e50-4d1d-88b4-93e577a81cfc'),
  ('cap-ident-0005', '7d53f0f0-e3c2-4a10-9b2f-fa40014cd568'),
  ('cap-ident-0005', 'c0e539dc-db63-41bd-bc03-b3f4062b481a'),
  ('cap-ident-0005', '2851ef1c-a324-462c-b5d4-1ed660849a51'),
  ('cap-ident-0005', '20f8b8ce-d765-49e0-bb34-057c0cf54a3b'),
  ('cap-ident-0006', '7c6d778b-c658-495a-a13d-560b871f7638'),
  ('cap-ident-0006', '87ad0fec-d08a-48e2-b524-fc44adf20ad1'),
  ('cap-ident-0006', '8877c425-f032-430a-bcc5-0c44808ed881'),
  ('cap-ident-0007', '8c72ad44-4505-4b36-9333-6737204a25ba'),
  ('cap-ident-0007', 'a73d1782-a614-4a3a-9e25-acff53ffe2a5'),
  ('cap-ident-0008', 'c0e539dc-db63-41bd-bc03-b3f4062b481a'),
  ('cap-ident-0008', '2851ef1c-a324-462c-b5d4-1ed660849a51'),
  ('cap-ident-0008', '23d0efb4-0e5e-48a5-bbc6-c483698ebcd6')
) AS m(cluster_id, content_item_id)
JOIN content_items c ON c.id = m.content_item_id
ON CONFLICT DO NOTHING;

-- Derive the counts from the membership rows just inserted. source_count is
-- distinct sources, not distinct items: the same number posted twice by one
-- source is one source, and counting it as two would read as corroboration.
UPDATE identifier_clusters ic
SET source_count = sub.source_count,
    content_item_count = sub.content_item_count,
    updated_at = NOW()
FROM (
    SELECT identifier_cluster_id,
           count(DISTINCT source_id)       AS source_count,
           count(DISTINCT content_item_id) AS content_item_count
    FROM identifier_cluster_items
    GROUP BY identifier_cluster_id
) sub
WHERE ic.id = sub.identifier_cluster_id
  AND (ic.source_count, ic.content_item_count) <> (sub.source_count, sub.content_item_count);

-- The same identifiers as extracted entities, one row per membership above, so
-- they also surface on the item itself and in the entity graph, and reach
-- Situation Binding, which reads extracted_entities and nothing else.
--
-- Derived from the membership rows, never listed by hand. A hand-written list
-- once covered 15 of the 29 memberships, and the 14 it missed were the ones
-- that put an identifier in more than one Narrative Cluster, so binding saw
-- nothing shared (issue #67). Type and value are read from the cluster row,
-- so an entity row and its cluster cannot disagree on spelling, and Engine C
-- finds every row already clustered and builds no duplicate.
--
-- This seed owns the cap-ent- rows and rebuilds them each run, so a row an
-- earlier version wrote under another id or spelling is replaced rather than
-- kept by DO NOTHING. Only synthetic cap-ent- rows are touched.
DELETE FROM extracted_entities
WHERE id LIKE 'cap-ent-%' AND labels->>'synthetic' = 'true';

INSERT INTO extracted_entities (id, content_item_id, entity_type, entity_text, confidence, language, created_at, labels)
SELECT 'cap-ent-' || substr(ic.id, length('cap-ident-') + 1) || '-' || ci.id,
       ci.id,
       ic.identifier_type,
       ic.identifier_value,
       -- What identifiers.py assigns; PHONE_IN as for a +91-prefixed number.
       CASE ic.identifier_type
           WHEN 'PHONE_IN'        THEN 0.95
           WHEN 'CRYPTO_TRC20'    THEN 0.9
           WHEN 'URL_DOMAIN'      THEN 0.9
           WHEN 'TELEGRAM_HANDLE' THEN CASE WHEN s.platform = 'telegram' THEN 0.9 ELSE 0.7 END
           ELSE 1.0
       END,
       ci.language,
       ci.captured_at,
       '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb
FROM identifier_cluster_items ici
JOIN identifier_clusters ic ON ic.id = ici.identifier_cluster_id
JOIN content_items ci       ON ci.id = ici.content_item_id
JOIN sources s              ON s.id = ci.source_id
WHERE ic.id LIKE 'cap-ident-%'
ON CONFLICT (id) DO NOTHING;

-- =============================================================================
-- 4. TRACKERS
-- Capability: a tracker is the case file. It carries a case number, an external
-- reference back to the originating FIR or file, a priority, an assignee, and
-- an audit trail. Content and signals are attached to it, and a conclusion is
-- recorded rather than the case simply going quiet.
-- =============================================================================

INSERT INTO trackers (id, case_number, org_id, topic_id, origin_cluster_id, title, external_case_ref, centroid, centroid_threshold, status, priority, assigned_to, created_by, concluded_by, concluded_at, closing_summary, created_at, updated_at, labels) VALUES
('cap-trk-0001', 'TRK-2026-0041', 'org-anshul', '6917b8b2-9202-45ec-af1c-5d24b543095b',
 'aca139d6-2fd4-5b01-978d-e5eeb8f8d71e',
 'Mahapanchayat mobilisation calls, Patna and Delhi',
 'FIR 214/2026 PS Kotwali Patna', NULL, 0.70, 'active', 'high',
 'a0000000-0000-0000-0000-000000000001', 'a0000000-0000-0000-0000-000000000002',
 NULL, NULL, NULL, '2026-07-17 13:00:00+00', '2026-07-21 09:20:00+00',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb),

('cap-trk-0002', 'TRK-2026-0042', 'org-anshul', '6917b8b2-9202-45ec-af1c-5d24b543095b',
 '3f6c4900-d1c5-5eba-837b-9c7f20a8f1a4',
 'Fund collection channels behind the recruitment campaign',
 NULL, NULL, 0.65, 'active', 'critical',
 'a0000000-0000-0000-0000-000000000001', 'a0000000-0000-0000-0000-000000000001',
 NULL, NULL, NULL, '2026-07-20 10:15:00+00', '2026-09-14 06:45:00+00',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb),

('cap-trk-0003', 'TRK-2026-0039', 'org-anshul', '6917b8b2-9202-45ec-af1c-5d24b543095b',
 'f4dbc1d3-d370-5b1b-a8be-0f9a74545f36',
 'Lucknow district unit activity',
 NULL, NULL, 0.70, 'watching', 'medium',
 NULL, 'a0000000-0000-0000-0000-000000000001',
 NULL, NULL, NULL, '2026-06-30 07:40:00+00', '2026-08-22 11:05:00+00',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb),

('cap-trk-0004', 'TRK-2026-0028', 'org-anshul', '6917b8b2-9202-45ec-af1c-5d24b543095b',
 NULL,
 'Edited recruitment-calendar image circulated as official order',
 'FIR 187/2026 PS Cyber Crime Lucknow', NULL, 0.75, 'concluded', 'high',
 'a0000000-0000-0000-0000-000000000001', 'a0000000-0000-0000-0000-000000000002',
 'a0000000-0000-0000-0000-000000000002', '2026-08-28 15:30:00+00',
 'Image traced to a single originating account on 22 July. Vision analysis returned a 0.48 manipulation probability and EXIF showed editor software with a modify time after the claimed capture. Two district pages retracted the post after notice. Referred to the cyber cell under the existing FIR, no further open-source action pending.',
 '2026-07-22 08:00:00+00', '2026-08-28 15:30:00+00',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb)
-- The case number is refreshed on a re-run, so a database seeded before case
-- numbers took the generator's TRK-YYYY-NNNN format is brought into line.
-- Limit: on a database whose sequence already generated one of these numbers
-- (28 promotions or more before the first seed), the unique index on
-- case_number rejects the row and the whole seed rolls back. That is loud by
-- design; renumber the seeded cases above the sequence rather than reuse one.
ON CONFLICT (id) DO UPDATE SET case_number = EXCLUDED.case_number;

-- Case numbers come from tracker_case_seq, which knows nothing of the numbers
-- written above. Move it past the highest one so the next generated number
-- follows them instead of restarting at 0001 and later colliding with them.
-- GREATEST keeps the sequence from moving backwards on a database that has
-- already generated numbers of its own.
SELECT setval('tracker_case_seq', GREATEST(
    (SELECT CASE WHEN is_called THEN last_value ELSE last_value - 1 END FROM tracker_case_seq),
    (SELECT COALESCE(MAX(substring(case_number FROM '^TRK-[0-9]{4}-([0-9]+)$')::bigint), 0)
       FROM trackers),
    1
), true);

-- Content attached to the case files. Mixed statuses show the review workflow:
-- confirmed items are analyst-verified, pending items are centroid matches the
-- matcher attached automatically and are awaiting a decision, so the tracker
-- grows without anything being auto-accepted into the case.
INSERT INTO tracker_content_items (tracker_id, content_item_id, attached_by, status, similarity_score, confirmed_by, confirmed_at, attached_at)
SELECT t.tracker_id, c.id, t.attached_by, t.status, t.similarity_score, t.confirmed_by, t.confirmed_at, t.attached_at
FROM (VALUES
  ('cap-trk-0001', 'eb6e6057-f793-434f-899d-561934376896', 'manual', 'confirmed', 0.94, 'a0000000-0000-0000-0000-000000000001', '2026-07-17 13:05:00+00'::timestamptz, '2026-07-17 13:02:00+00'::timestamptz),
  ('cap-trk-0001', 'c0e539dc-db63-41bd-bc03-b3f4062b481a', 'manual', 'confirmed', 0.92, 'a0000000-0000-0000-0000-000000000001', '2026-07-17 13:06:00+00'::timestamptz, '2026-07-17 13:03:00+00'::timestamptz),
  ('cap-trk-0001', '2851ef1c-a324-462c-b5d4-1ed660849a51', 'manual', 'confirmed', 0.90, 'a0000000-0000-0000-0000-000000000001', '2026-07-17 13:07:00+00'::timestamptz, '2026-07-17 13:04:00+00'::timestamptz),
  ('cap-trk-0001', '808555de-b94c-4c61-8159-c84c302bf21a', 'auto',   'pending',   0.81, NULL, NULL, '2026-07-18 07:10:00+00'::timestamptz),
  ('cap-trk-0001', '7d53f0f0-e3c2-4a10-9b2f-fa40014cd568', 'auto',   'pending',   0.78, NULL, NULL, '2026-07-18 07:10:00+00'::timestamptz),
  ('cap-trk-0002', '8c72ad44-4505-4b36-9333-6737204a25ba', 'manual', 'confirmed', 0.88, 'a0000000-0000-0000-0000-000000000001', '2026-07-20 10:25:00+00'::timestamptz, '2026-07-20 10:20:00+00'::timestamptz),
  ('cap-trk-0002', '91516722-b361-4f74-97a9-c4e6d06dc604', 'manual', 'confirmed', 0.86, 'a0000000-0000-0000-0000-000000000001', '2026-07-20 10:26:00+00'::timestamptz, '2026-07-20 10:21:00+00'::timestamptz),
  ('cap-trk-0002', 'a95d2912-5f80-4d5f-915b-6196dfe435f0', 'manual', 'confirmed', 0.84, 'a0000000-0000-0000-0000-000000000001', '2026-07-21 09:00:00+00'::timestamptz, '2026-07-21 08:55:00+00'::timestamptz),
  ('cap-trk-0002', '53398923-ce7d-48f5-b1fb-bac7ef8a1b34', 'auto',   'pending',   0.72, NULL, NULL, '2026-08-02 04:30:00+00'::timestamptz),
  ('cap-trk-0003', '7c6d778b-c658-495a-a13d-560b871f7638', 'manual', 'confirmed', 0.89, 'a0000000-0000-0000-0000-000000000001', '2026-06-30 07:50:00+00'::timestamptz, '2026-06-30 07:45:00+00'::timestamptz),
  ('cap-trk-0004', 'c0e539dc-db63-41bd-bc03-b3f4062b481a', 'manual', 'confirmed', 0.95, 'a0000000-0000-0000-0000-000000000002', '2026-07-22 08:10:00+00'::timestamptz, '2026-07-22 08:05:00+00'::timestamptz),
  ('cap-trk-0004', '23d0efb4-0e5e-48a5-bbc6-c483698ebcd6', 'manual', 'confirmed', 0.83, 'a0000000-0000-0000-0000-000000000002', '2026-07-22 08:11:00+00'::timestamptz, '2026-07-22 08:06:00+00'::timestamptz)
) AS t(tracker_id, content_item_id, attached_by, status, similarity_score, confirmed_by, confirmed_at, attached_at)
JOIN content_items c ON c.id = t.content_item_id
ON CONFLICT DO NOTHING;

-- Signals linked into the case files, so a tracker shows why it was opened.
INSERT INTO tracker_signals (tracker_id, signal_id, linked_at, linked_by)
SELECT l.tracker_id, s.id, l.linked_at, l.linked_by
FROM (VALUES
  ('cap-trk-0001', 'mobilization_call',        '2026-07-17 13:01:00+00'::timestamptz, 'a0000000-0000-0000-0000-000000000001'),
  ('cap-trk-0002', 'multi_source_convergence', '2026-07-20 10:18:00+00'::timestamptz, 'a0000000-0000-0000-0000-000000000001')
) AS l(tracker_id, signal_type, linked_at, linked_by)
JOIN signals s
  ON s.signal_type = l.signal_type
 AND s.topic_id = '6917b8b2-9202-45ec-af1c-5d24b543095b'
 AND s.id = (SELECT id FROM signals s2 WHERE s2.signal_type = l.signal_type AND s2.topic_id = '6917b8b2-9202-45ec-af1c-5d24b543095b' ORDER BY s2.created_at LIMIT 1)
ON CONFLICT DO NOTHING;

-- Analyst notes: the human reasoning the report cannot generate.
INSERT INTO tracker_notes (id, tracker_id, user_id, body, created_at, labels) VALUES
('cap-note-0001', 'cap-trk-0001', 'a0000000-0000-0000-0000-000000000001',
 'Two mahapanchayat calls, Patna on 17 July and Delhi within the same 48 hours. Identical phrasing in both, which points at a central drafting source rather than independent district action. Bus-departure post from Lucknow is a pending match at 0.81 and looks related, holding for confirmation until the district unit is identified.',
 '2026-07-18 09:30:00+00', '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb),
('cap-note-0002', 'cap-trk-0001', 'a0000000-0000-0000-0000-000000000002',
 'Raised to high priority. Crowd photo EXIF GPS is consistent with the stated Patna venue and the vision count is 118 persons against a claimed figure an order of magnitude larger. The gap itself is the reportable fact.',
 '2026-07-19 11:15:00+00', '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb),
('cap-note-0003', 'cap-trk-0002', 'a0000000-0000-0000-0000-000000000001',
 'One UPI handle appears across 4 distinct sources and 7 items, alongside a TRON wallet in two of the same posts. A single collection endpoint reused across platforms is the strongest structural link in this topic so far. Escalated to critical.',
 '2026-07-21 09:20:00+00', '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb),
('cap-note-0004', 'cap-trk-0003', 'a0000000-0000-0000-0000-000000000001',
 'Low volume, 2 items in six weeks. Holding at watching rather than closing, since the backup channel handle overlaps with tracker TRK-2026-0041.',
 '2026-08-22 11:05:00+00', '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb)
ON CONFLICT (id) DO NOTHING;

-- Tracker audit trail. Every state change on a case file is recorded.
INSERT INTO tracker_audit_log (id, tracker_id, action, actor_id, detail, created_at) VALUES
('cap-taud-0001', 'cap-trk-0001', 'created',        'a0000000-0000-0000-0000-000000000002', '{"origin_cluster_id": "aca139d6-2fd4-5b01-978d-e5eeb8f8d71e", "case_number": "TRK-2026-0041"}'::jsonb, '2026-07-17 13:00:00+00'),
('cap-taud-0002', 'cap-trk-0001', 'assigned',       'a0000000-0000-0000-0000-000000000002', '{"assigned_to": "a0000000-0000-0000-0000-000000000001"}'::jsonb, '2026-07-17 13:01:00+00'),
('cap-taud-0003', 'cap-trk-0001', 'content_added',  'a0000000-0000-0000-0000-000000000001', '{"content_item_id": "eb6e6057-f793-434f-899d-561934376896", "attached_by": "manual"}'::jsonb, '2026-07-17 13:07:00+00'),
('cap-taud-0004', 'cap-trk-0001', 'priority_changed','a0000000-0000-0000-0000-000000000002', '{"priority": "high"}'::jsonb, '2026-07-19 11:15:00+00'),
('cap-taud-0005', 'cap-trk-0002', 'created',        'a0000000-0000-0000-0000-000000000001', '{"case_number": "TRK-2026-0042"}'::jsonb, '2026-07-20 10:15:00+00'),
('cap-taud-0006', 'cap-trk-0002', 'priority_changed','a0000000-0000-0000-0000-000000000001', '{"priority": "critical"}'::jsonb, '2026-07-21 09:20:00+00'),
('cap-taud-0007', 'cap-trk-0004', 'created',        'a0000000-0000-0000-0000-000000000002', '{"case_number": "TRK-2026-0028"}'::jsonb, '2026-07-22 08:00:00+00'),
('cap-taud-0008', 'cap-trk-0004', 'status_changed', 'a0000000-0000-0000-0000-000000000002', '{"status": "concluded", "closing_summary": "Referred to the cyber cell under the existing FIR."}'::jsonb, '2026-08-28 15:30:00+00')
-- Refreshed on a re-run, for the case number above and so that a database
-- seeded before these rows used the actions and detail keys the API writes
-- is brought into line.
ON CONFLICT (id) DO UPDATE SET action = EXCLUDED.action, detail = EXCLUDED.detail;

-- =============================================================================
-- 5. KEYWORD ALERT RULES AND TRIGGERS
-- Capability: standing watch terms an analyst sets. A match pushes over the
-- WebSocket immediately, so a named phrase does not wait for the clustering
-- and signal cycle. Rules cover both English and Hindi terms.
-- =============================================================================

INSERT INTO keyword_alert_rules (id, topic_id, keywords, match_mode, is_active, notify_websocket, created_by, org_id, created_at, updated_at, labels) VALUES
('cap-alert-0001', '6917b8b2-9202-45ec-af1c-5d24b543095b',
 ARRAY['महापंचायत', 'mahapanchayat', 'sansad chalo'], 'any', true, true,
 'a0000000-0000-0000-0000-000000000001', 'org-anshul', '2026-06-20 06:00:00+00', '2026-06-20 06:00:00+00',
 '{"domain": "alert", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb),
('cap-alert-0002', '6917b8b2-9202-45ec-af1c-5d24b543095b',
 ARRAY['bus', 'रवाना', 'depart'], 'any', true, true,
 'a0000000-0000-0000-0000-000000000001', 'org-anshul', '2026-07-01 05:30:00+00', '2026-07-01 05:30:00+00',
 '{"domain": "alert", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb),
-- match_mode 'all' is deliberately narrow: both terms must appear, which is how
-- an analyst suppresses the noise a single common word would generate.
('cap-alert-0003', '6917b8b2-9202-45ec-af1c-5d24b543095b',
 ARRAY['fund', 'audited'], 'all', true, true,
 'a0000000-0000-0000-0000-000000000001', 'org-anshul', '2026-07-05 04:20:00+00', '2026-07-05 04:20:00+00',
 '{"domain": "alert", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb),
-- Inactive rule, retained for the record rather than deleted.
('cap-alert-0004', '6917b8b2-9202-45ec-af1c-5d24b543095b',
 ARRAY['bharti calendar', 'भर्ती कैलेंडर'], 'any', false, false,
 'a0000000-0000-0000-0000-000000000002', 'org-anshul', '2026-05-28 09:00:00+00', '2026-08-30 12:00:00+00',
 '{"domain": "alert", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true, "deactivated_reason": "superseded by cap-alert-0001"}'::jsonb)
ON CONFLICT (id) DO NOTHING;

INSERT INTO keyword_alert_triggers (id, rule_id, content_item_id, matched_keywords, triggered_at, labels)
SELECT t.id, t.rule_id, c.id, t.matched_keywords, t.triggered_at,
       '{"domain": "alert", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb
FROM (VALUES
  ('cap-trig-0001', 'cap-alert-0001', 'eb6e6057-f793-434f-899d-561934376896', ARRAY['महापंचायत'],       '2026-07-17 11:52:00+00'::timestamptz),
  ('cap-trig-0002', 'cap-alert-0001', 'c0e539dc-db63-41bd-bc03-b3f4062b481a', ARRAY['महापंचायत'],       '2026-07-17 06:08:00+00'::timestamptz),
  ('cap-trig-0003', 'cap-alert-0001', '2851ef1c-a324-462c-b5d4-1ed660849a51', ARRAY['महापंचायत'],       '2026-07-17 07:00:00+00'::timestamptz),
  ('cap-trig-0004', 'cap-alert-0001', 'ea522dc5-2e50-4d1d-88b4-93e577a81cfc', ARRAY['sansad chalo'],    '2026-07-19 08:15:00+00'::timestamptz),
  ('cap-trig-0005', 'cap-alert-0001', '48d44937-769e-4b5b-891e-99293f6096ca', ARRAY['sansad chalo'],    '2026-07-19 14:22:00+00'::timestamptz),
  ('cap-trig-0006', 'cap-alert-0002', '808555de-b94c-4c61-8159-c84c302bf21a', ARRAY['रवाना'],           '2026-07-18 05:40:00+00'::timestamptz),
  ('cap-trig-0007', 'cap-alert-0003', '8c72ad44-4505-4b36-9333-6737204a25ba', ARRAY['fund', 'audited'], '2026-06-19 05:58:00+00'::timestamptz)
) AS t(id, rule_id, content_item_id, matched_keywords, triggered_at)
JOIN content_items c ON c.id = t.content_item_id
ON CONFLICT (id) DO NOTHING;

-- =============================================================================
-- 6. SOURCE ASSESSMENTS
-- Capability: a per-source brief. Rather than judging a source by a single
-- number, the assessment shows the window it covers, the volume and quality
-- behind the score, and the credibility snapshot at generation time.
-- =============================================================================

INSERT INTO source_assessments (id, topic_id, source_id, org_id, time_window_start, time_window_end, stats, platform_metadata, brief_md, confidence_score, source_snapshot, content_item_count, generated_at, generation_error, arq_job_id, created_at, updated_at, labels) VALUES
('cap-sa-0001', '6917b8b2-9202-45ec-af1c-5d24b543095b', '4cd7dfba-2349-4fec-8dd9-1e89fbaf487c', 'org-anshul',
 '2026-06-01 00:00:00+00', '2026-07-21 00:00:00+00',
 '{"item_count": 13, "languages": {"en": 6, "hi": 7}, "mean_quality": 0.61, "corroborated_items": 5, "contradicted_items": 3, "median_lag_hours": 1.4, "unique_identifiers": 6}'::jsonb,
 '{"channel_type": "broadcast", "subscriber_estimate": 41200, "forwarding_enabled": true, "first_seen": "2026-06-05"}'::jsonb,
 'Highest-tempo source in the topic and consistently the first to publish, with a median lag of 1.4 hours ahead of open web reporting. Accuracy does not match that speed: 3 of 13 items were contradicted by higher-credibility sources, and one carried media returning a 0.83 manipulation probability. Credibility was reduced twice in the window, from 58 to 42. Treat as an early-warning tripwire and never as sole corroboration. Its practical value is identifier density, contributing 6 of the 8 identifier clusters in this topic.',
 0.74,
 '{"credibility_score": 42, "platform": "telegram", "name_at_generation": "CJP Updates", "assessed_at_score_source": "credibility_audit_log"}'::jsonb,
 13, '2026-09-15 06:10:00+00', NULL, 'cap-job-sa-0001', '2026-09-15 06:05:00+00', '2026-09-15 06:10:00+00',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb),

('cap-sa-0002', '6917b8b2-9202-45ec-af1c-5d24b543095b', '1708b121-302a-444f-b215-bc6d5e1d03ec', 'org-anshul',
 '2026-06-01 00:00:00+00', '2026-09-15 00:00:00+00',
 '{"item_count": 38, "languages": {"hi": 38}, "mean_quality": 0.88, "corroborated_items": 31, "contradicted_items": 0, "median_lag_hours": 9.7, "unique_identifiers": 0}'::jsonb,
 '{"feed_type": "rss", "publish_cadence": "multiple daily", "paywall_detected": false}'::jsonb,
 'The reliability anchor for Hindi coverage in this topic. Zero contradicted items across 38, mean quality 0.88, and credibility raised once on corroboration from 76 to 80. Publishes roughly 9.7 hours behind social sources, so it confirms rather than warns. Carries no identifiers, which is expected of mainstream reporting and is why it cannot replace the social sources for network mapping.',
 0.93,
 '{"credibility_score": 80, "platform": "rss", "name_at_generation": "BBC Hindi India"}'::jsonb,
 38, '2026-09-15 06:12:00+00', NULL, 'cap-job-sa-0002', '2026-09-15 06:06:00+00', '2026-09-15 06:12:00+00',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb),

-- generated_at NULL with generation_error set: the honest failure state. The
-- row exists and says why it is empty, rather than showing a blank brief.
('cap-sa-0003', '6917b8b2-9202-45ec-af1c-5d24b543095b', '19ade1da-4897-4c55-9027-acc998721f12', 'org-anshul',
 '2026-08-01 00:00:00+00', '2026-09-15 00:00:00+00',
 '{"item_count": 10, "languages": {"en": 10}, "mean_quality": 0.34, "paywall_stubs": 6}'::jsonb,
 '{"feed_type": "rss", "paywall_detected": true}'::jsonb,
 NULL, NULL,
 '{"credibility_score": 58, "platform": "rss"}'::jsonb,
 10, NULL, 'insufficient content above quality floor: 6 of 10 items were paywall stubs', 'cap-job-sa-0003',
 '2026-09-15 06:07:00+00', '2026-09-15 06:14:00+00',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb)
ON CONFLICT (id) DO NOTHING;

-- =============================================================================
-- 7. ANALYST PINS
-- Capability: the map is not read-only. An analyst adds ground truth the
-- geocoder cannot infer, and those pins sit alongside auto-geocoded locations.
-- =============================================================================

INSERT INTO analyst_pins (id, topic_id, org_id, latitude, longitude, label, analyst_id, labels, created_at, updated_at) VALUES
('cap-pin-0001', '6917b8b2-9202-45ec-af1c-5d24b543095b', 'org-anshul', 25.5941, 85.1376,
 'Gandhi Maidan, Patna - stated mahapanchayat venue, EXIF GPS on cap-media-0001 matches',
 'a0000000-0000-0000-0000-000000000001',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb,
 '2026-07-18 09:35:00+00', '2026-07-18 09:35:00+00'),
('cap-pin-0002', '6917b8b2-9202-45ec-af1c-5d24b543095b', 'org-anshul', 26.8467, 80.9462,
 'Lucknow - bus departure point named in Hindi post, not present in any geocoded entity',
 'a0000000-0000-0000-0000-000000000001',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb,
 '2026-07-18 09:40:00+00', '2026-07-18 09:40:00+00'),
('cap-pin-0003', '6917b8b2-9202-45ec-af1c-5d24b543095b', 'org-anshul', 28.6273, 77.2167,
 'Jantar Mantar, Delhi - permission refused, second mahapanchayat call',
 'a0000000-0000-0000-0000-000000000001',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb,
 '2026-07-19 10:05:00+00', '2026-07-19 10:05:00+00'),
('cap-pin-0004', '6917b8b2-9202-45ec-af1c-5d24b543095b', 'org-anshul', 21.1458, 79.0882,
 'Nagpur - permission refused per open reporting, no further activity observed',
 'a0000000-0000-0000-0000-000000000002',
 '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb,
 '2026-07-20 08:15:00+00', '2026-07-20 08:15:00+00')
ON CONFLICT (id) DO NOTHING;

-- =============================================================================
-- 8. REPORT SOURCE WARNINGS
-- Capability: the counterpart to report immutability (architectural rule 4).
-- A report is never edited, so when a source it relied on is later downgraded,
-- the report carries a warning instead. The reader sees that the snapshot has
-- aged without the record being rewritten.
-- =============================================================================

INSERT INTO report_source_warnings (id, report_id, source_id, source_name, warning_type, old_score, new_score, created_at, updated_at, labels)
SELECT w.id, r.id, w.source_id, w.source_name, w.warning_type, w.old_score, w.new_score, w.created_at, w.updated_at,
       '{"domain": "osint", "owner_org": "anveshak", "classification": "OPEN", "synthetic": true}'::jsonb
FROM (VALUES
  ('cap-warn-0001', '71719b15-262e-43d8-b007-b18dab0a9267', '4cd7dfba-2349-4fec-8dd9-1e89fbaf487c', 'CJP Updates',    'credibility_downgraded', 50.0, 42.0, '2026-09-16 05:55:00+00'::timestamptz, '2026-09-16 05:55:00+00'::timestamptz),
  ('cap-warn-0002', '71719b15-262e-43d8-b007-b18dab0a9267', '19ade1da-4897-4c55-9027-acc998721f12', 'Scroll.in',      'credibility_downgraded', 66.0, 58.0, '2026-09-16 05:55:00+00'::timestamptz, '2026-09-16 05:55:00+00'::timestamptz)
) AS w(id, report_id, source_id, source_name, warning_type, old_score, new_score, created_at, updated_at)
JOIN reports r ON r.id = w.report_id
ON CONFLICT (id) DO NOTHING;

COMMIT;

-- =============================================================================
-- Verification
-- =============================================================================
\echo ''
\echo 'Rows now present (synthetic rows from this seed in parentheses):'
SELECT 'media_assets'             AS tbl, count(*) total, count(*) FILTER (WHERE labels->>'synthetic' = 'true') synthetic FROM media_assets
UNION ALL SELECT 'vision_results',          count(*), count(*) FILTER (WHERE labels->>'synthetic' = 'true') FROM vision_results
UNION ALL SELECT 'credibility_audit_log',   count(*), count(*) FILTER (WHERE labels->>'synthetic' = 'true') FROM credibility_audit_log
UNION ALL SELECT 'identifier_clusters',     count(*), count(*) FILTER (WHERE labels->>'synthetic' = 'true') FROM identifier_clusters
UNION ALL SELECT 'identifier_cluster_items',count(*), 0                                                     FROM identifier_cluster_items
UNION ALL SELECT 'trackers',                count(*), count(*) FILTER (WHERE labels->>'synthetic' = 'true') FROM trackers
UNION ALL SELECT 'tracker_content_items',   count(*), 0                                                     FROM tracker_content_items
UNION ALL SELECT 'tracker_signals',         count(*), 0                                                     FROM tracker_signals
UNION ALL SELECT 'tracker_notes',           count(*), count(*) FILTER (WHERE labels->>'synthetic' = 'true') FROM tracker_notes
UNION ALL SELECT 'keyword_alert_rules',     count(*), count(*) FILTER (WHERE labels->>'synthetic' = 'true') FROM keyword_alert_rules
UNION ALL SELECT 'keyword_alert_triggers',  count(*), count(*) FILTER (WHERE labels->>'synthetic' = 'true') FROM keyword_alert_triggers
UNION ALL SELECT 'source_assessments',      count(*), count(*) FILTER (WHERE labels->>'synthetic' = 'true') FROM source_assessments
UNION ALL SELECT 'analyst_pins',            count(*), count(*) FILTER (WHERE labels->>'synthetic' = 'true') FROM analyst_pins
UNION ALL SELECT 'report_source_warnings',  count(*), count(*) FILTER (WHERE labels->>'synthetic' = 'true') FROM report_source_warnings
ORDER BY tbl;
