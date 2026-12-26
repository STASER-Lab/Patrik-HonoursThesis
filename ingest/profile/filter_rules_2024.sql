-- Candidate rules for removing bot and test repositories, compared side by side.
WITH repositories AS (
  SELECT
    events,
    distinct_actors             AS actors,
    top_actor_events / events   AS top_share,
    events / distinct_actors    AS events_per_actor
  FROM `your_project.your_dataset.repository_ranking_2024`
  JOIN `your_project.your_dataset.repository_actors_2024` USING (repo_id)
),
kept AS (
  SELECT rule, events
  FROM repositories
  CROSS JOIN UNNEST([
    STRUCT('a: no filter' AS rule, TRUE AS passes),
    STRUCT('b: actors >= 2', actors >= 2),
    STRUCT('c: actors >= 3', actors >= 3),
    STRUCT('d: actors >= 5', actors >= 5),
    STRUCT('e: actors >= 3, top <= 0.8', actors >= 3 AND top_share <= 0.8),
    STRUCT('f: actors >= 3, top <= 0.5', actors >= 3 AND top_share <= 0.5),
    STRUCT('g: e + events/actor <= 1000',
           actors >= 3 AND top_share <= 0.8 AND events_per_actor <= 1000),
    STRUCT('h: e + events/actor <= 500',
           actors >= 3 AND top_share <= 0.8 AND events_per_actor <= 500)
  ])
  WHERE passes
)
SELECT
  rule,
  COUNT(*)                                          AS repos,
  SUM(events)                                       AS events,
  ROUND(SUM(events) / MAX(SUM(events)) OVER (), 3)  AS share_of_all_events,  -- rule a keeps all
  APPROX_QUANTILES(events, 100)[OFFSET(50)]         AS p50_events,
  APPROX_QUANTILES(events, 100)[OFFSET(99)]         AS p99_events,
  MAX(events)                                       AS max_events
FROM kept
GROUP BY rule
ORDER BY rule;
