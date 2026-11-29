# Comments

`ytstudio comments` lists comment threads and moderates them. It is built
for the scripted case where the YouTube Studio UI gets in the way:
filtering threads, approving or rejecting in bulk, exporting JSON for
downstream tooling.

## List

```bash
ytstudio comments list --video <video-id>
ytstudio comments list --video <video-id> -o json | jq

# Held queue for one video, newest first
ytstudio comments list --video <video-id> --status held --sort time

# Whole held queue of the channel
ytstudio comments list --status held -n 500 -o json
```

`--status` accepts `published`, `held`, or `spam` (mapped internally to
YouTube's `published`, `heldForReview`, and `likelySpam` values). It works
with and without `--video`. `--sort` accepts `time` or `relevance`; the
YouTube API only honours `relevance` for a single video, so
`--sort relevance` requires `--video <id>`. Omit `--video` to list across
the channel (time-sorted only).

`--limit/-n` is the number of comments to return. The CLI reads as many
pages of 100 as it needs (1 quota unit per page).

### Unanswered comments

```bash
ytstudio comments list --unanswered -n 50 -o json
```

`--unanswered` returns only threads where the channel owner has not replied.
Threads that the owner started are left out. It works only with published
comments.

### Signals in JSON output

`-o json` adds fields that the CLI calculates without a model. They are
evidence for the reader, not a decision:

| Field | Meaning |
|---|---|
| `author_channel_id` | Channel id of the author. Use it to find repeat authors. |
| `reply_count` | Number of replies in the thread. |
| `has_link` | The text contains a link (`https://`, `www.`, or `host/path` such as `t.me/x`). |
| `link_hosts` | The hosts of those links. |
| `off_channel_link` | At least one link goes to a host that is not YouTube. |
| `duplicate_of` | Id of an earlier comment with the same text (case, punctuation and spacing ignored) on another video or from the same author. Texts shorter than 15 characters are not compared. |
| `impersonation_suspect` | The display name is close to the channel title or handle, and the author is not the channel owner. |

Duplicates are found only in the comments of one command run, so raise `-n`
to compare across more of the backlog.

## Approve and reject

```bash
ytstudio comments publish <comment-id> [<comment-id> ...]            # preview
ytstudio comments publish <comment-id> [<comment-id> ...] --execute  # apply

ytstudio comments reject <comment-id> [<comment-id> ...]             # preview
ytstudio comments reject <comment-id> [<comment-id> ...] --execute   # apply
ytstudio comments reject <comment-id> --ban --execute                # also ban the author
```

Both commands are **dry-run by default**. The preview shows the author, the
text, the video and the signals of each comment, and changes nothing. Add
`--execute` to apply. `--ban` also needs `--execute`.

The preview reads the comments from the API, not from your input. It looks up
each id by thread id, then by comment id, then in the held and spam queues,
and last in the local moderation log. If an id is not found, the command lists
it, changes nothing and exits with code 1.

### Moderation log

`--execute` appends to `profiles/<name>/moderation-log.jsonl` **before** each
API call. Each line has the comment id, author, author channel id, text, video
id, a timestamp and the action. After the call the CLI appends an `applied` or
`failed` line for each id.

This log is the only record of a rejected comment. The API cannot list
rejected comments, and a reject also hides all replies of the comment. To undo
a reject, run `comments publish <ids>` with the ids from the log. The preview
then shows the text from the log. It is not documented if YouTube accepts a
publish on a rejected comment.

### Batches and partial failure

The CLI sends up to 50 ids per API call. If a call fails, the CLI stops,
prints the ids that were applied and the ids that were not, and exits with
code 1. Run the command again with the ids that were not applied.

## Reply

```bash
ytstudio comments reply <comment-id> --text "Thanks for watching!"            # preview
ytstudio comments reply <comment-id> --text "Thanks for watching!" --execute  # post
```

`reply` is dry-run by default: it shows the comment and the reply text. With
`--execute` it posts the reply and prints the new reply id. Replies are flat
on YouTube: `<comment-id>` must be a **top-level** comment id (the `id` shown
by `comments list`), not the id of another reply. Passing a reply id (or an
otherwise invalid id) returns a clear error.

## Triage with an agent

The agent does the judgement; the CLI supplies the context and a safe write
path. Store the channel's rules once with `ytstudio profile policy edit` (see
[Profiles](profiles.md#moderation-policy)). The loop and the label set are in
the bundled agent skill (`skills/ytstudio/SKILL.md`).

!!! note "Quota"

    `comments.setModerationStatus` and `comments.insert` (reply) each cost
    about 50 quota units per call. A preview costs about 1 unit per 50 ids.
    For larger moderation runs, see [API quota](api-quota.md).
