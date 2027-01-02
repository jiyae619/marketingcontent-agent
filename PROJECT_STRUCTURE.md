# Project structure

```
server.py, *.py      backend, see PYTHON_FILES_GUIDE.md
routes/              what each address of the server does
feedback_db/         the database, one file per topic
src/                 web page (React)
docs/                writing instructions for each platform
scripts/             event-form writer, tools and tests (test_*.py)
testing/core/        quality rules and the eval runner
testing/golden/      posts with known mistakes, for scoring the judge
testing/test_data/   example inputs and published posts
testing/results/     saved test output, and feedback.db: your posts and reviews (not in git)
tools/bughunt/       automatic checks, also run by GitHub
references/          older notes, kept for history
.env.example         settings to copy to .env (never commit .env)
```
