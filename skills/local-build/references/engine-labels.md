# Engine labels

Read this when `menu` or `models` shows `engine_label`. The string is computed when you read it. Menu omits an empty label. Models text omits it. `models --json` keeps `"engine_label": ""`.

`run` and `serve` follow the decision below. `check` records the installed lock build. A failed check of the build the row was measured on is a label on `run` and does not refuse it.

| `engine_label` | What it means | Blocks `run` | Blocks `check` |
|---|---|---|---|
| `legacy pin; build unverified against row` | The image is a legacy or row pin, and its digest is not the row's base digest. | No | Yes. `check` needs an installed lock build. |
| `engine state bypassed (<variable>)` | An image variable overrides the lock. | No | Yes. Unset that variable to check the lock build. |
| `running image does not match engines.lock.json` | The live image is not in the lock. | No | No |
| `newer build <installed> (row measured on <tested>)`, or `older`, or `different` | The installed build differs from the row and has not been accepted or checked. | Yes, until `check` passes, `--accept-build`, or `--override-check` | No |
| `accepted, not checked` | That differing build was accepted. No check has passed on it. | No. A later failed check still blocks `run` unless `--override-check` is passed. | No |
| `checked on <installed>, kit not rerun` | `check` passed on this differing build. The kit was not run again. | No | No |
| `check failed at <step>` | A recorded check failed at that step. A build phrase may be joined in front with `; `. | Only when the installed build differs from the row. The measured build does not refuse. `--override-check` lets a differing build continue. | No |

`serve` and `run` can append two suffixes, joined with `; `.

| Suffix | What it means |
|---|---|
| `override` | `--override-check` was passed. The label is a differing build, or a failed check. |
| `measurement skipped the gate` | `--measure` started when `serve` would have refused. A failed check adds `; a failed check was passed over`. |

`--override-check` is for `serve` and `run`. `check` refuses it.
