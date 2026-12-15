# Rules for working in this repository

This is a public repository for a bachelor's thesis testbed. It holds what is needed to run the experiment and check its results, nothing else.

## What goes in
- Code (`testbed/`), tests (`tests/`), scenarios (`scenarios/`), configs (`configs/`) and the README.
- Run logs, manifests and reports of runs that the thesis reports, exported with `python -m testbed export` (never the private signing keys in `runs/<name>/keys/`).
- Golden sets needed to reproduce an agreement figure: the sample, the labelling guide and the labels (`golden/<name>/`).
- Rendered examples of what the model sees (`docs/S01_*.md`).

## What stays out
- Working notes, findings lists, plans, drafts, records of how a check was done, review pages and generated transcripts. Those go to the project folder, not the repo.
- Anything personal: real names, e-mail addresses, local paths, machine names. All scenario data is fictional.
- API keys or other secrets, in any file or commit message.
- Correspondence with the supervisor.

## How to change things
- Work on a branch and open a pull request; never push to main.
- Keep a change to the experiment's stimulus or scoring in its own commit, with the reason in the message, and note it in the README where the design is described. Never change a logged run; re-score into a new directory with `python -m testbed rescore`.
- Run `python -m pytest -q` and `python -m testbed validate` before pushing.
- Keep the README in step with the code, and describe in it only what the repository contains.
