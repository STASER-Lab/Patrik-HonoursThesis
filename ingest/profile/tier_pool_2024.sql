-- The tier pool: repositories that pass rule g of filter_rules_2024.sql.
-- Export the result as ingest/select/pool.csv.
SELECT repo_id, events
FROM `your_project.your_dataset.repository_ranking_2024`
JOIN `your_project.your_dataset.repository_actors_2024` USING (repo_id)
WHERE distinct_actors >= 3
  AND top_actor_events / events <= 0.8
  AND events / distinct_actors <= 1000
ORDER BY repo_id;
