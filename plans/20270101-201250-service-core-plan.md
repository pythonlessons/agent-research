## Plan: Research service core and command line

Run one Claude web research job from a job file, with source tracking, cost and a run cap.

**Branch:** feat/service-core
**Autonomy:** L3

**Phase 1: Core and command line**
- **Objective:** A server tool loop, the searched URL list, usage, cost and a run cap.
- **Risk:** HIGH
- **Acceptance criteria:**
    - A `pause_turn` reply resumes and keeps each paused block.
    - No request starts when the spend plus the headroom is above `max_usd`.
    - A URL from model text only is not in the searched list.
    - A broken request adds the headroom to the spend.
    - A model with no price is refused before any call.
- **Boundaries:** No HTTP server and no live provider call.
