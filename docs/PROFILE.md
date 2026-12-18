# Profile design and maintenance

## Editorial Observatory

The wordmark establishes the profile’s identity, with Services, Portfolio, and Contact links immediately after the introduction. Selected work uses one stacked monochrome illustration for three project names and statuses. Its symbols are decorative. Keep the project headings, descriptions, and existing links in native Markdown, and check the image labels at a 320 px viewport in both themes. List technologies by category and describe research with its own project entry.

The hero is complete as a static image and animates a few marks only when the visitor allows motion. The hero, selected work, and public activity chart have light and dark images, with light as the fallback.

Project and contract references are the [Aelios studio](https://aelios.jp/), [services](https://aelios.jp/build/), [portfolio](https://aelios.jp/portfolio/), and [Totonou Fixed Costs on the App Store](https://apps.apple.com/jp/app/id6469480108).

## Public GitHub activity

The generator uses two unauthenticated GitHub REST GET endpoints for `inu-codes`.

- [`/users/inu-codes/events/public`](https://api.github.com/users/inu-codes/events/public?per_page=100&page=1) supplies up to three pages of 100 events. It counts Push, Create, Delete, Issues, IssueComment, PullRequest, PullRequestReview, PullRequestReviewComment, and Release events marked public, with an exact actor match. Event IDs are deduplicated across pages. The exclusion for pushes, branch creation, and branch deletion on `profile-generated` applies only to the exact repository `inu-codes/inu-codes`. The current UTC week is partial. The chart shows it alongside the previous three weeks, starting on Monday. The feed can be delayed by up to six hours and covers at most 30 days or 300 events. At 300 fetched rows, every weekly total is labeled as a lower bound. The counts measure events returned by this feed and cannot establish human-authored commit counts, hours, or private activity.
- [`/users/inu-codes/repos`](https://api.github.com/users/inu-codes/repos?type=owner&per_page=100&page=1) supplies the current count of returned public owned repositories and the sum of their `stargazers_count` values, including forks and archived repositories. The generator validates all pages and aborts on duplicate repository IDs, ambiguous pagination, or 30 full pages without a confirmed end.

Only aggregate numbers, UTC week dates, and fixed labels reach the SVGs. A valid empty feed produces zeros. An empty page immediately after an advertised next link aborts either listing. After a full page with no next link or declared end, an extra empty page can confirm the end. An unavailable or invalid response aborts the run, so the previous successful display can remain visible. The images carry week dates and may remain unchanged on days when the results match.

Keep the public activity caption explicit about scope. Account events can include AI-assisted work, the chart excludes private activity, and the counts do not measure human work.

## Generation and publishing

`python3 -B -m unittest discover -s tests -v` runs the offline contract and fixture checks. `python3 -B scripts/profile_activity.py /path/to/new-staging-directory` fetches live public data and creates the named staging directory after both SVGs pass validation. Use a new path whose parent already exists. The directory will contain `activity-light.svg` and `activity-dark.svg`.

1. Before merging the reviewed profile changes, generate and inspect a live pair and seed `profile-generated` as a separate branch with a tree containing only those two regular files. Verify both raw images are readable without authentication.
2. After the review is merged, the **Refresh profile activity** workflow runs daily at 03:23 UTC. To run it manually, open Actions, select the workflow, and run it from `main`. It uses standard GitHub-hosted runners for a public repository and the public API, with zero extra service cost. GitHub may pause scheduled runs after 60 days of repository inactivity.
3. The read-only job tests, renders, and stages the pair. Both generation and publishing validate the four consecutive UTC Monday dates, weekly counts and cap markers, and repository and star totals. Both files must exactly match the renderer for their named themes and the same data. The publisher requires the final displayed Monday to match the current UTC week, including when the SVGs are identical to the checked-out pair. It accepts only the two expected files on the existing generated branch. It skips identical results only if the remote branch still points to the checked-out commit, and pushes a normal fast-forward update only to that branch. A missing branch, rejected push, invalid data, or failed check stops the refresh.
4. To pause updates, disable **Refresh profile activity** in Actions. To restore a previous pair, disable the workflow, restore the two SVGs from a known-good generated-branch commit in a new commit on `profile-generated`, and review the images before re-enabling it. To remove the chart entirely, remove its references and workflow through a reviewed change on `main`.
