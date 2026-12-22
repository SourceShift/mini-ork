# Expected output: 01-hello-world

From a dry run of mini-ork 0.12.0 in an empty git repository. Paths are shortened, and
run ids and process ids differ each time. Later versions may add or remove nodes.

```
$ MINI_ORK_DRY_RUN=1 mini-ork run code-fix ./kickoff.md
task_class=code_fix
workflow_version=latest
kickoff=./kickoff.md
[dry-run] would write task_class=code_fix to DB run row
profile_path=.mini-ork/runs/run-1797965415-88959/run_profile.dryrun.json
profile_status=needs_answers
profile_confidence=0.65
profile_questions=["What command should prove this run succeeded?"]
plan_path=.mini-ork/runs/run-1797965415-88959/plan.dryrun.json
task_class=code_fix
    nodes:    16 (from workflow.yaml)
[dry-run] would dispatch node_id=planner node_type=planner model_lane=planner: planner
[dry-run] would dispatch node_id=independent_check_author node_type=researcher model_lane=codex_lens: independent_check_author
[dry-run] would dispatch node_id=implementer node_type=implementer model_lane=worker: implementer
[dry-run] would dispatch node_id=typecheck node_type=verifier model_lane=verifier: typecheck
[dry-run] would dispatch node_id=fallbacks node_type=verifier model_lane=verifier: fallbacks
[dry-run] would dispatch node_id=security node_type=verifier model_lane=verifier: security
[dry-run] would dispatch node_id=hypotheses node_type=verifier model_lane=verifier: hypotheses
[dry-run] would dispatch node_id=deception node_type=verifier model_lane=verifier: deception
[dry-run] would dispatch node_id=test node_type=verifier model_lane=verifier: test
[dry-run] would dispatch node_id=dependencies node_type=verifier model_lane=verifier: dependencies
[dry-run] would dispatch node_id=security_oracle node_type=verifier model_lane=verifier: security_oracle
[dry-run] would dispatch node_id=reviewer node_type=reviewer model_lane=reviewer: reviewer
[dry-run] would dispatch node_id=eval node_type=eval model_lane=judge: eval
[dry-run] would dispatch node_id=publisher node_type=publisher model_lane=publisher: publisher
[dry-run] would dispatch node_id=contributor node_type=contributor model_lane=contributor: contributor
  [skip] rollback — no failures (escalates_to edge not triggered)
  [verdict] run-level verdict.dryrun.json: pass (failed_nodes=0)

execute: all nodes complete
{
  "verdict": "dry-run",
  "artifact_path": "",
  "task_class": "code_fix",
  "pass_count": 0,
  "fail_count": 0,
  "results": []
}
```

The `pass` in `verdict.dryrun.json` means that no node failed, because none ran. It says
nothing about the change. The last verdict, `dry-run`, is the one to read.
