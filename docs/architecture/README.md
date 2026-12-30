# Architecture overhaul

Start with [ARCHITECTURE.md](ARCHITECTURE.md).

That document records the distilled project goals, the diagnosis of the current
runtime, the decision-model foundation in `backend/app/kernel/`, and the
prioritized roadmap for later passes.

The deployed application remains `backend/app/v2/` until later slices migrate
persistence, workflow execution, and views onto the kernel.
