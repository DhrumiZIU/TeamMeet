"""
app/services/workspace — Local Sprint & Project Workspace domain services.

Modules:
  constants        issue types, priorities, link types, workflow defaults
  jql              tokenizer + parser → AST for the safe query language (pure, no DB)
  jql_compile      AST → SQLAlchemy expressions with bound parameters over a field whitelist
  access           role / department / watcher scoping for issues and projects
  projects         default project, lazy key back-fill, legacy-status reconcile, workflow loading
  workflow         transition validators (allowed transitions, blocker note, proof of work, WIP limits)
  activity         field-level change log
  issues           issue CRUD, comments, links, watchers, clone, delete/restore, serialisation
  sprints          sprint lifecycle + carry-forward
  events           issue events → automation + Teams templates
  automation       local rules engine with loop protection
  reports          burndown, burnup, velocity, sprint report, flow reports, capacity
  teams_templates  Teams notification text templates
"""
