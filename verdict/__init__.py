"""The prosecutor's verdict vocabulary. See tokens.py for the extraction logic.

A durable, cross-run journal (ADR-0019's "sole source of truth") is deliberately NOT built
yet -- Milestone 1 only needs to pass a verdict from the `prosecute` job to the `decide` job
within one workflow run, which GitHub Actions' own job outputs already do without any shared
mutable storage. A durable store (not git -- concurrent writers across worktrees/workflow
runs contending for one branch is exactly the class of problem this estate has already been
burned by) is a real decision for a later milestone, once something actually needs
cross-run history.
"""
