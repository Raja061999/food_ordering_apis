# Project rules
- The full specification is in docs/SPEC.md. Read it at the start of every session.
- Read docs/PROGRESS.md to see what is already built.
- Work on ONE phase (or sub-phase) at a time. Never start the next phase until I say "continue".
- Follow the commenting and Swagger standard in SPEC.md Part 3 for every file.
- Every pattern class needs the PATTERN / WHY / HOW TO EXTEND / USED BY docstring.
- Do not use Redis as a queue. Kafka is the only queue.
- After finishing a phase: run the app and tests, fix failures, update docs/PROGRESS.md, then stop and wait.
- If something in the spec is unclear or too big, say so and propose a smaller step instead of guessing.
- From the first shared or staging deployment on, applied migrations are immutable; fixes go in new revisions. Until then, editing an unshared migration is allowed only with a documented dev-DB reset (alembic/README.md).
