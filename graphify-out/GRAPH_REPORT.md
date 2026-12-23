# Graph Report - E  (2026-12-24)

## Corpus Check
- cluster-only mode — file stats not available

## Summary
- 222 nodes · 451 edges · 12 communities (8 shown, 4 thin omitted)
- Extraction: 92% EXTRACTED · 8% INFERRED · 0% AMBIGUOUS · INFERRED: 35 edges (avg confidence: 0.91)
- Token cost: 0 input · 0 output

## Graph Freshness
- Built from commit: `f97ff7b9`
- Run `git rev-parse HEAD` and compare to check if the graph is stale.
- Run `graphify update .` after code changes (no API cost).

## Community Hubs (Navigation)
- Core Agent Abstractions
- Offline Demo Evaluation
- QA Readback Integration
- JobTree
- ThePioneerEmpire
- Readback Comparison Validation
- Run Record Rollup
- check
- pull_request_template.md

## God Nodes (most connected - your core abstractions)
1. `Result` - 24 edges
2. `Core` - 23 edges
3. `JobTree` - 20 edges
4. `Request` - 17 edges
5. `check()` - 15 edges
6. `call()` - 14 edges
7. `Model` - 13 edges
8. `Reback` - 12 edges
9. `Context` - 11 edges
10. `Failure` - 11 edges

## Surprising Connections (you probably didn't know these)
- `Hướng dẫn cho Copilot` --references--> `main()`  [INFERRED]
  .github/copilot-instructions.md → demo.py
- `ContractTests` --uses--> `Request`  [INFERRED]
  test_contract.py → team_agent/contracts.py
- `ContractTests` --uses--> `Result`  [INFERRED]
  test_contract.py → team_agent/contracts.py
- `fixture()` --uses--> `Result`  [INFERRED]
  test_contract.py → team_agent/contracts.py
- `Changes` --uses--> `Result`  [INFERRED]
  test_v21.py → team_agent/contracts.py

## Import Cycles
- None detected.

## Communities (12 total, 4 thin omitted)

### Community 0 - "Core Agent Abstractions"
Cohesion: 0.16
Nodes (16): Act, Context, Extract, Failure, Handler, Inspect, Model, Observe (+8 more)

### Community 1 - "Offline Demo Evaluation"
Cohesion: 0.08
Nodes (12): demo(), computer(), process(), vision(), ok(), stable_three(), run_task(), Core (+4 more)

### Community 2 - "QA Readback Integration"
Cohesion: 0.16
Nodes (4): call(), QaTests, Reback, verify_args()

### Community 3 - "JobTree"
Cohesion: 0.11
Nodes (6): check_job(), check_zip_size(), find_secret(), _read_json(), _trial_task(), JobTree

### Community 4 - "ThePioneerEmpire"
Cohesion: 0.09
Nodes (22): Bắt đầu và đồng bộ nhánh, Các bước của chủ repo sau PR thiết lập, Hướng dẫn cộng tác, Kiểm thử và pull request, Nhánh và phạm vi phụ trách, main(), Hướng dẫn cho Copilot, 1. Bắt đầu trong 30 phút (+14 more)

### Community 5 - "Readback Comparison Validation"
Cohesion: 0.19
Nodes (6): Verify, compare(), matches_type(), same(), handle(), re_read()

### Community 7 - "check"
Cohesion: 0.14
Nodes (5): balances(), check(), ContractTests, fixture(), Changes

### Community 8 - "pull_request_template.md"
Cohesion: 0.50
Nodes (3): Chủ sở hữu, Kiểm thử, Phạm vi

## Knowledge Gaps
- **4 thin communities (<3 nodes) omitted from report** — run `graphify query` to explore isolated nodes.

## Suggested Questions
_Questions this graph is uniquely positioned to answer:_

- **Why does `main()` connect `ThePioneerEmpire` to `Offline Demo Evaluation`?**
  _High betweenness centrality (0.189) - this node is a cross-community bridge._
- **Are the 4 inferred relationships involving `Result` (e.g. with `Core` and `ContractTests`) actually correct?**
  _`Result` has 4 INFERRED edges - model-reasoned connections that need verification._
- **Should `Offline Demo Evaluation` be split into smaller, more focused modules?**
  _Cohesion score 0.08246225319396051 - nodes in this community are weakly interconnected._
- **Are the 7 inferred relationships involving `Core` (e.g. with `Act` and `Failure`) actually correct?**
  _`Core` has 7 INFERRED edges - model-reasoned connections that need verification._
- **Should `JobTree` be split into smaller, more focused modules?**
  _Cohesion score 0.10793650793650794 - nodes in this community are weakly interconnected._
- **Are the 5 inferred relationships involving `Request` (e.g. with `Core` and `handle()`) actually correct?**
  _`Request` has 5 INFERRED edges - model-reasoned connections that need verification._
- **Should `ThePioneerEmpire` be split into smaller, more focused modules?**
  _Cohesion score 0.08666666666666667 - nodes in this community are weakly interconnected._