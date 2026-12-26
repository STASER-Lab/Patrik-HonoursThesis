-- Accounts active in each repository in 2024, to filter out bot and test repositories.
-- Save the result as table repository_actors_2024.
SELECT
  repo.id                                        AS repo_id,
  COUNT(DISTINCT actor.id)                       AS distinct_actors,
  APPROX_TOP_COUNT(actor.id, 1)[OFFSET(0)].count AS top_actor_events
FROM `githubarchive.month.2024*`
WHERE type IN ('IssuesEvent', 'PullRequestEvent', 'IssueCommentEvent',
               'PullRequestReviewEvent', 'PullRequestReviewCommentEvent')
GROUP BY repo_id;
