# The adapters behind the port

The port in `forge/port/` is written in the platform's words. Behind it sit
four services outside the platform, each filled by an adapter of its own,
grouped by what the service is:

```
git/       the git host: forgejo/, and fake/ for tests
ci/        the CI: fake.py for tests
objects/   the store run logs are kept in: s3.py, fake.py
mail/      the mail server invite mail goes through: smtp.py, fake.py
```

`build` in `__init__.py` picks one of each from the settings, `UNICON_FORGE`
for the git host, and joins them into the one `Forge` the services see
(`JoinedForge`). `fakes.py` joins the fakes the same way, in one shared world
(`fake_world.py`): one clock, one log of every call, one outage switch.
`cached.py` puts a small per-read cache in front. Every git host names
repositories and builds and reads ids with the one grammar in `ids.py`, since
the platform names every repository itself; `http.py` is the retrying client
the adapters that speak HTTP share.

The groups never import each other, none imports `services` or `db`, and the
shared modules import no group; the import-linter contracts in
`pyproject.toml` fail the build otherwise.

The lists below are also what fix the database boundary: anything not on
them is platform state, held in the package's own tables, and stays there
when a service changes.

## What a git host must provide

| Requirement | Forgejo | GitLab |
|---|---|---|
| An identity provider the platform signs users in through, returning a credential to act as them | OpenID Connect with PKCE; OAuth2 access and refresh tokens | OpenID Connect with PKCE; OAuth2 access and refresh tokens |
| Scoped roles that inherit downward: a role at an org reaches every contest and task in it, and every role one person holds read in one call, by them or by the platform | Teams, one per role per scope; an org-level team covers every repository, new ones included; a contest's teams are attached to its repository and its tasks', a task's to its own; no organiser's team is a repository admin, since an admin may delete a tag's protection; a person's teams listed by them, or by the platform's account for them with `sudo` | Group members with inherited access; a subgroup per contest, a project per task; a user's memberships from the admin API |
| Places only the platform's account creates, in an org or in a person's own name, which that person then owns | `MAX_CREATION_LIMIT = 0` and no team may create; the site administrator creates in an org, or under a person with `POST /admin/users/{username}/repos` | Projects limit 0 for users; the admin creates a project in a group, or under a user with `POST /projects/user/:user_id` |
| Per-workspace write access for one contestant or one team's members | Collaborators on the workspace repositories | Project members with Developer access |
| Protected versions only the platform's account may create, even against an account with admin rights over the place, each able to carry a short note | Protected tags on `*` in a task or workflow repository and on `submission/*` in a submission one, allowed for the platform's account, `UNICON_FORGE_PLATFORM_ACCOUNT`, only; a publication is an annotated tag whose message is its note | Protected tags by role, emulated: the platform's account is the only Maintainer, so it alone may create them; the tag's message is the note |
| File writes with a conflict check on the previous version, several files as one change, made by the platform's account and recorded as the organiser's | Contents API with the blob SHA each file was read at, the multi-file endpoint for a save, its `author` and `committer` the organiser's name and the private address Forgejo gives their account, their username at its `NO_REPLY_ADDRESS` | Commits API with `last_commit_id`, `author_name` and `author_email` |
| A contest's and a task's files changed by the platform's account alone, even against an account with admin rights over the place, while the organisers' teams keep `write` for uploads and threads | A protected `main` whose push and merge allow-lists name the platform's account alone, applied to admins | A protected branch that allows push and merge to Maintainers, the platform's account being the only one |
| History nobody can rewrite, even with admin rights over the place | A protected `main`, which refuses every force-push | A protected branch with force push off |
| Small files read by their content token, several in one call where the host allows | `GET /repos/{owner}/{repo}/git/blobs?shas=`, as many to a call as fit its URL | GraphQL `repository.blobs`, by path |
| A content token that is the same for the same content, so two versions compare without reading them | The blob SHA | The blob SHA |
| History and rollback | Git log; a rollback is a new commit | Commits list; a rollback is a new commit |
| Threads with labels and comments for announcements and clarifications | Issues with labels and comments | Issues with labels and notes |
| Big files | Git LFS with the object store behind it | Git LFS with the object store behind it |
| A searchable mark on a workflow, with stars, and who reads a workflow changed by the platform's account for a person the host says may write it | Topic `unicon-workflow`, set by the platform; stars; visibility and read collaborators set by the platform after the person's own read of the repository shows `push` | Project topics; stars; visibility and Reporter members set by the admin |
| A copy of a workflow from a version, without a fork relationship | A new repository created from the source tree at that version | A new project created from the source tree at that version |
| Event push to the platform | One org-level webhook, signed, allowed only to the backend's hostname | Group webhooks are a paid feature, emulated with a per-project webhook created with each project |
| Accounts that can be deactivated reversibly and deleted with what they own | Admin API: `active` flag; their repositories deleted, then the account without purge, so their questions and answers stay under the ghost user | Admin API: block and unblock; delete with hard delete |

## What a CI must provide

| Requirement | Forgejo Actions |
|---|---|
| A CI the grading port sits in front of. It runs the task's `grade.yml`, `save.yml` or `score.yml` at a publication's tag, dispatched by the platform, on a machine carrying the label it is given. A job checks the task and the workflows out with its own token, and a grading's submission with a token made for that grading alone, which reads its one repo and is deleted once the grading ends. It reads one run's status and times, lists its artifacts, and serves each artifact's zip | Workflow dispatch at `published/<n>`; runner labels; the job token; a `read:repository` token of the platform's account limited to one repo, made and deleted with its password; `GET runs/{id}`, its artifacts and their zips |

## The object store and the mail server

The store holds each grading run's log, written by the machine through a
presigned URL and read back bounded (`objects/s3.py`, any S3 store; Garage
in the deployment). The mail server sends invite mail over SMTP
(`mail/smtp.py`); without one, nothing is mailed.
