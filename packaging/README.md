# Packaging a reviewer checkpoint

These files build the folder we send to reviewers before a release. The folder holds the bench
content, the Runner and a static copy of the Explorer, with a reviewer README on top.

| File | What it does |
|---|---|
| `package-checkpoint.sh` | Builds the checkpoint folder from one branch of each repo. |
| `checkpoint-README.md` | The README at the top of the checkpoint folder. Edit it for each checkpoint. |
| `snapshot_explorer.py` | Saves a static, browse-only copy of the Explorer. The build script calls it. It adds the content's canary string (`CANARY.txt`) as a visible line on every page. |
| `validate-content.sh` | Runs the bench content's validator, the same check its CI runs. |

## Before you start

- Docker, Python 3 and git.
- The bench content checked out next to this repo, as `careerbench-content` (or
  `eval-persona-goal-content`). Pass `--content DIR` if it's somewhere else.
- The same checkpoint branch, for example `checkpoint/2026-11-08`, committed in both repos. The
  script packages the branch, not your working tree. The branch doesn't need this `packaging/`
  folder: the script and the README come from whatever you have checked out.

## Build a checkpoint

1. Check the content: `packaging/validate-content.sh --summary`
2. Update `checkpoint-README.md` for this checkpoint.
3. Build: `packaging/package-checkpoint.sh --date 2026-11-08`

The folder is built in `dist/careerbench-checkpoint-<date>/`, which git ignores. The script
doesn't zip it. Read through the folder, open `careerbench-explorer/index.html`, then zip it
yourself. The zip should leave out `.DS_Store` files.

The Runner in the checkpoint has no git history and no `packaging/` folder. The content is a new
git repo with one commit, so its history doesn't ship either.
