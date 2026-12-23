# Graph Report - E  (2026-12-24)

## Corpus Check
- cluster-only mode — file stats not available

## Summary
- 192 nodes · 417 edges · 12 communities (6 shown, 6 thin omitted)
- Extraction: 93% EXTRACTED · 7% INFERRED · 0% AMBIGUOUS · INFERRED: 31 edges (avg confidence: 0.91)
- Token cost: 22,954 input · 1,755 output

## Graph Freshness
- Built from commit: `bc186329`
- Run `git rev-parse HEAD` and compare to check if the graph is stale.
- Run `graphify update .` after code changes (no API cost).

## Community Hubs (Navigation)
- Core Agent Abstractions
- Offline Demo Evaluation
- QA Readback Integration
- Pre-Pack Checklist
- Job Tree Integrity Tests
- Readback Comparison Validation
- Run Record Rollup
- Budget Ledger Tracking
- Contract Behavior Tests

## God Nodes (most connected - your core abstractions)
1. `Result` - 24 edges
2. `Core` - 23 edges
3. `JobTree` - 20 edges
4. `Request` - 17 edges
5. `check()` - 15 edges
6. `Model` - 13 edges
7. `call()` - 13 edges
8. `Context` - 11 edges
9. `Failure` - 11 edges
10. `Reback` - 11 edges

## Surprising Connections (you probably didn't know these)
- `ContractTests` --uses--> `Request`  [INFERRED]
  test_contract.py → team_agent/contracts.py
- `ContractTests` --uses--> `Result`  [INFERRED]
  test_contract.py → team_agent/contracts.py
- `fixture()` --uses--> `Result`  [INFERRED]
  test_contract.py → team_agent/contracts.py
- `Changes` --uses--> `Result`  [INFERRED]
  test_v21.py → team_agent/contracts.py
- `ui()` --calls--> `Result`  [EXTRACTED]
  test_v21.py → team_agent/contracts.py

## Import Cycles
- None detected.

## Communities (12 total, 6 thin omitted)

### Community 0 - "Core Agent Abstractions"
Cohesion: 0.13
Nodes (18): run_task(), Act, Context, Extract, Failure, Handler, Inspect, Model (+10 more)

### Community 1 - "Offline Demo Evaluation"
Cohesion: 0.08
Nodes (11): demo(), computer(), process(), vision(), main(), ok(), stable_three(), missing_for_review() (+3 more)

### Community 2 - "QA Readback Integration"
Cohesion: 0.17
Nodes (4): call(), QaTests, Reback, verify_args()

### Community 3 - "Pre-Pack Checklist"
Cohesion: 0.18
Nodes (5): check_job(), check_zip_size(), find_secret(), _read_json(), _trial_task()

### Community 5 - "Readback Comparison Validation"
Cohesion: 0.20
Nodes (6): Verify, compare(), matches_type(), same(), handle(), re_read()

### Community 8 - "Contract Behavior Tests"
Cohesion: 0.35
Nodes (3): check(), ContractTests, fixture()

## Knowledge Gaps
- **6 thin communities (<3 nodes) omitted from report** — run `graphify query` to explore isolated nodes.

## Suggested Questions
_Questions this graph is uniquely positioned to answer:_

- **Why does `JobTree` connect `Job Tree Integrity Tests` to `Pre-Pack Checklist`?**
  _High betweenness centrality (0.162) - this node is a cross-community bridge._
- **Are the 4 inferred relationships involving `Result` (e.g. with `Core` and `ContractTests`) actually correct?**
  _`Result` has 4 INFERRED edges - model-reasoned connections that need verification._
- **Should `Core Agent Abstractions` be split into smaller, more focused modules?**
  _Cohesion score 0.13225371120107962 - nodes in this community are weakly interconnected._
- **Why does `Result` connect `Core Agent Abstractions` to `Contract Behavior Tests`, `Offline Demo Evaluation`, `Readback Comparison Validation`, `Budget Ledger Tracking`?**
  _High betweenness centrality (0.137) - this node is a cross-community bridge._
- **Are the 7 inferred relationships involving `Core` (e.g. with `Act` and `Failure`) actually correct?**
  _`Core` has 7 INFERRED edges - model-reasoned connections that need verification._
- **Should `Offline Demo Evaluation` be split into smaller, more focused modules?**
  _Cohesion score 0.08235294117647059 - nodes in this community are weakly interconnected._
- **Why does `Core` connect `Core Agent Abstractions` to `Offline Demo Evaluation`, `Budget Ledger Tracking`?**
  _High betweenness centrality (0.131) - this node is a cross-community bridge._